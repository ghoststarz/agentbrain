"""自主聊天后台「念头发酵（Fermentation）」模块。

设计目标：
- 把 impulse_pool 中规则抽取的「冷素材卡片」（带时间戳、旁白腔）在后台用轻量 LLM 消化成
  「熟念头（spark + opener_mode + hook_angle + avoid）」，大幅降低前台一轮零工具开口的认知负载；
- 复用 mem-broker 现成的后台模型路由（proactive_worker / proactive_hermes），不另起一套密钥管理；
- 严格 fail-open：未启用 proactive、超日配额、模型不可用、超时、JSON 非法或命中人称拦截时，
  静默跳过，原卡片仍可按规则态正常调度，绝不阻塞策展与开口。
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import replace
from typing import Any, Callable

from agentbrain.config import (
    AppConfig,
    ProactiveConfigError,
    resolve_effective_model_backend,
    validate_proactive_worker_config,
)
from agentbrain.impulse import (
    OPENER_MODES,
    VALID_ENERGY_LEVELS,
    VALID_OPENER_MODES,
    ImpulseStore,
    _META_NOISE_RE,
    _clean_snippet,
    render_impulse_summary,
    resolve_impulse_persona,
    resolve_opener_meta,
)
from agentbrain.proactive_clock import ensure_utc
from agentbrain.proactive_hermes import HermesBridgeError, call_hermes_framework_model
from agentbrain.proactive_worker import (
    ModelTransportError,
    _extract_soul_for_diary,
    call_openai_compatible_model,
)
from agentbrain.prompt_lib import load_soul

_LOGGER = logging.getLogger(__name__)
_UNSET = object()
_DEFAULT_FORBIDDEN_SELF_RE = re.compile(r"她")

# 不同 topic_type 的推荐候选发起模式池（按自然度排序，仍会避开最近 4 次冷却）
_TOPIC_MODE_AFFINITY: dict[str, tuple[str, ...]] = {
    "open_thread": ("callback_riff", "casual_ask", "playful_poke", "half_hook"),
    "cross_channel": ("callback_riff", "playful_poke", "gentle_check", "casual_ask", "half_hook"),
    "memory_echo": ("callback_riff", "half_hook", "quiet_musing", "weird_thought", "casual_ask"),
    "ongoing_thread": ("life_spark", "half_hook", "shared_wonder", "quick_choice", "callback_riff"),
    "daily_detail": ("micro_moment", "playful_poke", "weird_thought", "life_spark", "honest_confess"),
    "box_inbox": ("half_hook", "shared_wonder", "casual_ask", "playful_poke"),
    "light_care": ("warm_care", "gentle_check", "micro_moment", "playful_poke", "honest_confess"),
    "freeform": ("quick_choice", "half_hook", "playful_poke", "mini_game", "micro_moment", "weird_thought", "life_spark", "casual_ask"),
    "world_watch": ("shared_wonder", "playful_poke", "half_hook", "weird_thought", "quick_choice"),
}


def _select_candidate_modes(
    card: dict[str, Any],
    recent_modes: list[tuple[str, str]],
) -> list[str]:
    """为卡片挑选 3 个避开最近冷却期的候选 opener_mode。"""
    topic_type = str(card.get("topic_type") or "daily_detail")
    bundle = card.get("context_bundle") or {}
    is_work = bool(bundle.get("is_work_context"))
    current_mode, _ = resolve_opener_meta(card.get("opener_mode"), topic_type)

    pool = list(_TOPIC_MODE_AFFINITY.get(topic_type, ("micro_moment", "playful_poke", "quick_choice")))
    if is_work:
        # 刚涉及工作上下文时，优先极轻关怀、轻戳、微日常，避开费脑子或盘问
        pool = ["gentle_check", "playful_poke", "micro_moment", "callback_riff"]
    elif topic_type == "freeform" and current_mode in VALID_OPENER_MODES:
        # 自由槽位优先尊重策展时轮换好的 mode，再补两个同级备选
        pool = [current_mode] + [m for m in pool if m != current_mode]

    recent_mode_set = {m for m, _c in recent_modes[:4]}
    recent_cat_set = {c for _m, c in recent_modes[:2]}

    fresh = [
        m for m in pool
        if m not in recent_mode_set and OPENER_MODES[m]["category"] not in recent_cat_set
    ]
    mid = [m for m in pool if m not in recent_mode_set and m not in fresh]
    fallback = [m for m in pool if m not in fresh and m not in mid]
    ordered = fresh + mid + fallback
    return ordered[:3] if ordered else [current_mode]


def _build_ferment_system_prompt(config: AppConfig) -> str:
    raw_soul = ""
    if config.broker.soul_path is not None:
        try:
            raw_soul = load_soul(config.broker.soul_path)
        except Exception:  # noqa: BLE001
            raw_soul = ""
    light_soul = _extract_soul_for_diary(raw_soul) if raw_soul else ""
    persona_block = f"【人格底色】\n{light_soul}\n\n" if light_soul else ""

    p_info = resolve_impulse_persona(config)
    agent_name = p_info["agent_name"]
    self_pron = p_info["self_pronoun"]
    user_chat = p_info["user_chat_pronoun"]
    user_diary = p_info["user_diary_label"]
    casual_style = p_info["casual_channel_style"]
    forbidden = p_info["forbidden_self_pronouns"]
    forbidden_clause = (
        f"绝不出现指代{self_pron}自己的第三人称（{'/'.join(forbidden)}），"
        if forbidden
        else ""
    )
    name_label = f"{self_pron}（{agent_name}）" if agent_name and agent_name != "Assistant" else self_pron

    return (
        f"{persona_block}"
        f"你现在在后台帮{name_label}整理一条待发给对面的「{user_chat}」的聊天念头。\n"
        "你的任务不是写最终消息，也不是写新闻摘要，而是把冷冰冰的素材消化成一个「熟念头」，"
        f"方便{self_pron}待会儿发一条自然轻巧的短消息（风格要求：{casual_style}）。\n\n"
        "严格要求：\n"
        f"1. 第一人称视角锁定：素材里写的「{user_diary}」就是眼前的「{user_chat}」。你的输出里一律自称「{self_pron}」、称对方「{user_chat}」，"
        f"{forbidden_clause}绝不提触发器/插件/预算/念头池/记忆库等系统词。\n"
        "2. 洗掉播报腔、死板时间戳和文艺散文腔：不要写“我刚翻了下记录”“像守着一壶没开的水”，"
        f"也不要凭空编造罐子/窗台/落叶小剧场；用{casual_style}提炼那个具体念头。\n"
        "3. 留接话缝隙：hook_angle 要指出怎么自然随口抛出去（像“改到哪儿了？我猜你昨晚趴下就睡了”这种轻巧熟人感），别把话说满。\n"
        "4. 只输出合法 JSON 对象，字段固定为：\n"
        '   {"opener_mode": "<候选之一>", "energy_level": "light|medium|deep", '
        f'"spark": "<{self_pron}为什么突然想提这个，20-90字第一人称>", '
        '"hook_angle": "<具体切入点或留白提示，10-60字>", '
        '"avoid": "<针对这条的避坑提醒，10-50字>"}'
    )


def _build_ferment_user_prompt(
    card: dict[str, Any],
    candidate_modes: list[str],
    recent_sent_texts: list[str],
    *,
    now_utc: dt.datetime | None = None,
) -> str:
    bundle = card.get("context_bundle") or {}
    t_type = str(card.get("topic_type") or "daily_detail")
    if now_utc is not None:
        rendered_summary, _ = render_impulse_summary(bundle, topic_type=t_type, now_utc=now_utc)
        summary = (rendered_summary or str(card.get("title") or "")).strip()
    else:
        summary = str(bundle.get("summary") or card.get("title") or "").strip()
    backgrounds = [str(b).strip() for b in (bundle.get("background") or []) if str(b).strip()]
    tone_hint = str(bundle.get("tone_hint") or "").strip()
    is_work = bool(bundle.get("is_work_context"))
    is_freeform = bool(bundle.get("is_freeform"))

    mode_lines = [
        f"- {m}（{OPENER_MODES[m]['label']} / {OPENER_MODES[m]['energy_level']}）：{OPENER_MODES[m]['guidance']}"
        for m in candidate_modes
        if m in OPENER_MODES
    ]

    parts = [
        f"【素材类型】{card.get('topic_type')}",
        f"【原始标题】{card.get('title')}",
        f"【素材摘要】{summary}",
    ]
    if backgrounds:
        parts.append("【关联背景】\n" + "\n".join(f"- {b}" for b in backgrounds[:2]))
    if tone_hint:
        parts.append(f"【原始分寸提示】{tone_hint}")
    if is_work:
        parts.append("【注意】这是对方工作场景残留，绝不要做成工作汇报、催进度或建议清单，只做极轻的陪伴或跳开话题。")
    if is_freeform:
        parts.append("【注意】这是无记忆锚点的自由起兴位，直接凭空构思一个具体、好玩、有画面感的小引子或小选择。")

    parts.append("【本次请优先从以下候选 opener_mode 中选一个最贴合的】\n" + "\n".join(mode_lines))

    if recent_sent_texts:
        parts.append(
            "【最近刚发过的 3 条主动消息（必须避开相似开头句式和切口）】\n"
            + "\n".join(f"- {t}" for t in recent_sent_texts[:3])
        )
    return "\n\n".join(parts)


def _default_model_caller(
    config: AppConfig,
    system_prompt: str,
    user_prompt: str,
) -> dict[str, Any]:
    """复用 proactive 后台模型路由发起一次轻量 JSON 调用。"""
    p_cfg = config.memory.proactive
    validate_proactive_worker_config(p_cfg)
    timeout_s = min(
        float(p_cfg.model_timeout_seconds),
        float(config.memory.impulse.ferment_timeout_s),
    )
    eff_cfg = replace(
        p_cfg,
        model_timeout_seconds=max(3.0, timeout_s),
        model_max_output_tokens=min(int(p_cfg.model_max_output_tokens), 512),
    )
    backend = resolve_effective_model_backend(eff_cfg)
    if backend == "openai_compatible":
        return call_openai_compatible_model(
            eff_cfg,
            user_prompt,
            system_prompt=system_prompt,
            temperature=0.65,
        )
    try:
        eff_app = replace(config, memory=replace(config.memory, proactive=eff_cfg))
        return call_hermes_framework_model(
            eff_app,
            system_prompt,
            user_prompt,
            temperature=0.65,
        )
    except HermesBridgeError as exc:
        raise ModelTransportError(str(exc)) from exc


def validate_fermented_payload(
    raw: Any,
    *,
    fallback_mode: str,
    topic_type: str,
    config: AppConfig | None = None,
    forbidden_self_re: Any = _UNSET,
) -> tuple[str, str, dict[str, str]] | None:
    """严格校验后台发酵 JSON；命中禁用第三人称自称或元噪音时拒绝返回 None。"""
    if not isinstance(raw, dict):
        return None
    raw_mode = str(raw.get("opener_mode") or "").strip()
    resolved_mode, meta = resolve_opener_meta(
        raw_mode if raw_mode in VALID_OPENER_MODES else fallback_mode,
        topic_type,
    )
    raw_energy = str(raw.get("energy_level") or "").strip().lower()
    energy_level = raw_energy if raw_energy in VALID_ENERGY_LEVELS else meta["energy_level"]

    spark = _clean_snippet(str(raw.get("spark") or ""), 120)
    hook_angle = _clean_snippet(str(raw.get("hook_angle") or ""), 90)
    avoid = _clean_snippet(str(raw.get("avoid") or ""), 90)

    if len(spark) < 8:
        return None
    combined = f"{spark} {hook_angle} {avoid}"
    if _META_NOISE_RE.search(combined):
        _LOGGER.debug("impulse fermentation rejected: meta noise detected")
        return None

    if forbidden_self_re is not _UNSET:
        eff_forbidden_re = forbidden_self_re
    elif config is not None:
        eff_forbidden_re = resolve_impulse_persona(config)["forbidden_re"]
    else:
        eff_forbidden_re = _DEFAULT_FORBIDDEN_SELF_RE

    if eff_forbidden_re is not None and eff_forbidden_re.search(spark):
        _LOGGER.debug("impulse fermentation rejected: forbidden third-person self pronoun detected")
        return None

    return (
        resolved_mode,
        energy_level,
        {
            "spark": spark,
            "hook_angle": hook_angle or meta["guidance"],
            "avoid": avoid or "不写汇报腔、不强行升华、不把话说死",
        },
    )


def ferment_pending_impulses(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime | None = None,
    model_caller: Callable[[AppConfig, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """对念头池中高分未发酵卡片执行受限次数的后台发酵（严格 fail-open）。"""
    imp_cfg = config.memory.impulse
    if not imp_cfg.ferment_enabled or imp_cfg.ferment_max_per_cycle <= 0 or imp_cfg.ferment_daily_cap <= 0:
        return {"ok": True, "fermented": 0, "skipped_reason": "disabled"}

    # 未传入测试 mock 时，要求后台 proactive 模型配置已就绪
    caller = model_caller or _default_model_caller
    if model_caller is None:
        if not config.memory.proactive.enabled:
            return {"ok": True, "fermented": 0, "skipped_reason": "proactive_disabled"}
        try:
            validate_proactive_worker_config(config.memory.proactive)
        except ProactiveConfigError:
            return {"ok": True, "fermented": 0, "skipped_reason": "model_unconfigured"}

    now_dt = ensure_utc(now_utc or store.clock.now_utc())
    used_today = store.count_fermented_today(now_utc=now_dt)
    remaining_today = max(0, int(imp_cfg.ferment_daily_cap) - used_today)
    if remaining_today <= 0:
        return {"ok": True, "fermented": 0, "skipped_reason": "daily_cap_reached"}

    batch_limit = min(int(imp_cfg.ferment_max_per_cycle), remaining_today)
    candidates = store.list_unfermented_pending(limit=batch_limit, now_utc=now_dt)
    if not candidates:
        return {"ok": True, "fermented": 0, "skipped_reason": "no_candidates"}

    recent_modes = store.recent_dispatched_modes(limit=4)
    recent_sent = store.recent_sent_texts(limit=3)
    sys_prompt = _build_ferment_system_prompt(config)

    fermented_ok = 0
    failed = 0
    for card in candidates:
        cand_modes = _select_candidate_modes(card, recent_modes)
        user_prompt = _build_ferment_user_prompt(card, cand_modes, recent_sent, now_utc=now_dt)
        try:
            raw_res = caller(config, sys_prompt, user_prompt)
        except Exception as exc:  # noqa: BLE001 —— fail-open
            _LOGGER.debug("impulse fermentation model call failed for #%s: %s", card["id"], exc)
            failed += 1
            continue

        validated = validate_fermented_payload(
            raw_res,
            fallback_mode=cand_modes[0],
            topic_type=str(card.get("topic_type") or "daily_detail"),
            config=config,
        )
        if validated is None:
            failed += 1
            continue

        resolved_mode, energy_level, ferm_dict = validated
        applied = store.apply_fermentation(
            impulse_id=int(card["id"]),
            opener_mode=resolved_mode,
            energy_level=energy_level,
            fermented=ferm_dict,
            now_utc=now_dt,
        )
        if applied:
            fermented_ok += 1
            # 同一批次内也把刚选好的 mode 记入局部冷却，避免同批全选同一种模式
            recent_modes.insert(0, (resolved_mode, OPENER_MODES[resolved_mode]["category"]))

    return {
        "ok": True,
        "fermented": fermented_ok,
        "failed": failed,
        "used_today": used_today + fermented_ok,
        "daily_cap": int(imp_cfg.ferment_daily_cap),
    }
