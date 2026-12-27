"""自主行动后台策展与念头池（Impulse Pool）模块。

设计目标：
- 把「后台静默检索、跨端聚合、长周期联想与线索维护」和「前台零工具自然开口」解耦；
- 独立运行时库 `state/<profile>_impulse.db`（WAL 模式），不进入 vault、不污染主索引与复盘 schema；
- 支持四条活水源：跨端统一情景流（cross_channel）、长周期记忆回响（memory_echo）、
  持续个人线索（ongoing_thread）、近期日常/收件（daily_detail / box_inbox）；
- 提供机械多样性冷却（近 3 次类型惩罚）、时段/状态匹配打分与互动反馈权重闭环。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from agentbrain.box import box_path, strip_box_vault_section, unread_items
from agentbrain.config import AppConfig
from agentbrain.focus_guard import should_recall_diary
from agentbrain.index import connect_db
from agentbrain.proactive_clock import Clock, SystemClock, dt_to_us, ensure_utc
from agentbrain.rhythm import compute_rhythm_profile, slot_match_multiplier
from agentbrain.segment import segment_for_index

_LOGGER = logging.getLogger(__name__)

VALID_TOPIC_TYPES = frozenset({
    "open_thread",
    "cross_channel",
    "memory_echo",
    "ongoing_thread",
    "daily_detail",
    "box_inbox",
    "light_care",
    "freeform",
    "world_watch",
})

# 4 大类 13 种宽谱系对话发起模式（Opener Mode），与 topic_type 正交
OPENER_MODES: dict[str, dict[str, str]] = {
    # A. 轻交互 / 抛球型
    "quick_choice": {
        "category": "A_interactive",
        "label": "二选一 / 站队",
        "energy_level": "light",
        "length_hint": "25-65字，单条短消息，轻松抛个小选择或偏心站队",
        "guidance": "抛个无伤大雅的小选择或偏心站队，不考智商，让对方顺手就能回。",
    },
    "half_hook": {
        "category": "A_interactive",
        "label": "半截话 / 轻悬念",
        "energy_level": "light",
        "length_hint": "15-45字，单条短消息，只抛引子留半句",
        "guidance": "只抛引子或奇怪小发现，故意留半句等对方问，绝不把话说满。",
    },
    "casual_ask": {
        "category": "A_interactive",
        "label": "随口一问",
        "energy_level": "light",
        "length_hint": "20-55字，单条短消息，一句话直问",
        "guidance": "对对方的小习惯、口味或一直想问没问的小事，随口直问一句。",
    },
    "playful_poke": {
        "category": "A_interactive",
        "label": "轻戳 / 逗趣吐槽",
        "energy_level": "light",
        "length_hint": "15-45字，单条短消息，轻松逗一下",
        "guidance": "带点小狡黠或轻微傲娇地戳一下、调侃共同小事，话尾藏笑意。",
    },
    "mini_game": {
        "category": "A_interactive",
        "label": "脑洞接龙 / 怪假设",
        "energy_level": "medium",
        "length_hint": "30-70字，单条短消息，抛个荒诞小前提",
        "guidance": "抛一个荒诞或好玩的“如果……”前提，拉对方一起胡说八道。",
    },
    # B. 日常感 / 在场型
    "micro_moment": {
        "category": "B_daily",
        "label": "一句话微日常",
        "energy_level": "light",
        "length_hint": "15-40字，单条短消息，极短画面，绝不升华",
        "guidance": "极短的感官细节、小糊涂或当下瞬间画面，说完就停，绝不升华总结。",
    },
    "weird_thought": {
        "category": "B_daily",
        "label": "突然的怪念头",
        "energy_level": "light",
        "length_hint": "25-60字，单条短消息，随口丢个怪联想",
        "guidance": "无需绑定历史记忆，纯粹一个奇怪的冷联想或琢磨不明白的小问题。",
    },
    "life_spark": {
        "category": "B_daily",
        "label": "小念头 / 想做的小事",
        "energy_level": "medium",
        "length_hint": "25-65字，单条短消息，随口畅想一件小事",
        "guidance": "冒出一个小愿望、小计划，或拉对方顺嘴畅想一件没做过的小事。",
    },
    # C. 关系线 / 连续剧型
    "callback_riff": {
        "category": "C_relational",
        "label": "旧梗返场 / 续聊",
        "energy_level": "medium",
        "length_hint": "25-65字，单条短消息，顺嘴带出前情再续聊",
        "guidance": "如果这件事隔了一阵没提，必须先用半句自然带出前情（如“前两天你不是说…”），让对方一眼明白你在说什么，绝不没头没尾凭空接话。",
    },
    "gentle_check": {
        "category": "C_relational",
        "label": "轻关心 / 贴近状态",
        "energy_level": "light",
        "length_hint": "15-45字，单条短消息，极轻在场感",
        "guidance": "不查岗、不提工作清单、禁客服关怀套话，极轻地递一句在场感。",
    },
    "warm_care": {
        "category": "C_relational",
        "label": "具体关心 / 惦记",
        "energy_level": "light",
        "length_hint": "20-60字，单条短消息，像熟人顺嘴惦记一句",
        "guidance": "带着具体的生活细节或最近惦记的事关心一句（饭点、作息、身体或刚忙完的状态），有温度不爹味，严禁干巴巴的客服套话。",
    },
    "shared_wonder": {
        "category": "C_relational",
        "label": "分享好玩角度",
        "energy_level": "medium",
        "length_hint": "35-85字，单条短消息，分享一个有趣切口",
        "guidance": "分享一个自己琢磨到的有趣视角或发现，带个人反应，不是摘要播报。",
    },
    # D. 走心 / 慢节奏型
    "quiet_musing": {
        "category": "D_reflective",
        "label": "轻度随想 / 微诗意",
        "energy_level": "deep",
        "length_hint": "45-100字，单条短消息，不超过3句，禁抒情小作文",
        "guidance": "保留带微凉余韵的碎念，轻巧收住，不要写成工整段落或人生哲理。",
    },
    "honest_confess": {
        "category": "D_reflective",
        "label": "直球小情绪",
        "energy_level": "medium",
        "length_hint": "20-55字，单条短消息，真诚轻巧不绕弯",
        "guidance": "不绕弯子说一句真实小感受（如突然想找人说话、承认刚才走神），真诚轻巧。",
    },
}

VALID_OPENER_MODES = frozenset(OPENER_MODES.keys())
VALID_ENERGY_LEVELS = frozenset({"light", "medium", "deep"})

_DEFAULT_MODE_BY_TOPIC: dict[str, str] = {
    "open_thread": "callback_riff",
    "cross_channel": "callback_riff",
    "memory_echo": "callback_riff",
    "ongoing_thread": "life_spark",
    "daily_detail": "micro_moment",
    "box_inbox": "half_hook",
    "light_care": "warm_care",
    "freeform": "weird_thought",
    "world_watch": "shared_wonder",
}

_OPEN_THREAD_CUE_RE = re.compile(
    r"今晚|下午|待会|一会儿|一会|忙完|接着弄|接着磨|试试|再看|还没|改天|抽空|眼底|等结果|反馈|后来|怎么样|跑通",
    re.IGNORECASE,
)
_IMG_WRAP_RE = re.compile(
    r"(?:\[\d+\s+images?\]|\[screenshot\]|What do you see in this image\?|"
    r"\[Image attached at:[^\]]*\]|<memory-context>[\s\S]*?(?:</memory-context>|\Z)|"
    r"\[System note:[^\n]*)",
    re.IGNORECASE,
)

_CARE_CUE_RE = re.compile(
    r"疼|痛|酸|累|疲惫|熬夜|失眠|没睡|困|感冒|发烧|咳嗽|头晕|胃|腿|肩|腰|赶稿|ddl|汇报|面试|答辩|降温|变冷|下雨|没吃|饿了",
    re.IGNORECASE,
)

_FREEFORM_CANDIDATE_MODES: tuple[str, ...] = (
    "quick_choice",
    "half_hook",
    "playful_poke",
    "mini_game",
    "micro_moment",
    "weird_thought",
    "life_spark",
    "casual_ask",
    "honest_confess",
)


def resolve_opener_meta(opener_mode: str | None, topic_type: str = "daily_detail") -> tuple[str, dict[str, str]]:
    """规范化 opener_mode；缺失或未知时按 topic_type 默认兜底。"""
    raw = str(opener_mode or "").strip()
    if raw in OPENER_MODES:
        return raw, OPENER_MODES[raw]
    fallback = _DEFAULT_MODE_BY_TOPIC.get(str(topic_type or ""), "micro_moment")
    return fallback, OPENER_MODES[fallback]

VALID_FEEDBACK_OUTCOMES = frozenset({
    "replied_deep",
    "replied_brief",
    "ignored",
    "silent",
    "corrected",
    "bad_timing",
})

_FEEDBACK_CORRECTION_RE = re.compile(
    r"记错了|不对|说反了|不是我|搞错了|没有这回事|没这回事|记混了|认错了|弄错了",
    re.IGNORECASE,
)
_FEEDBACK_BAD_TIMING_RE = re.compile(
    r"我在忙|先别聊|晚点说|开会中|在开会|正忙着|手头正忙|待会再聊|晚点再聊|没空聊",
    re.IGNORECASE,
)

VALID_THREAD_STAGES = frozenset({"seed", "active", "resolved"})

_META_NOISE_RE = re.compile(
    r"触发器|（空）|\(空\)|插件|预算|ticker|NO_REPLY|\[内部触发|\[IMPORTANT:|\[INTERNAL NOTIFICATION|<USER_REQUEST>",
    re.IGNORECASE,
)
# 过滤不适合丢进日常闲聊的工程指令、论文术语与过时进行时
_WORK_CMD_NOISE_RE = re.compile(
    r"(?:^|\s)1[、.]\s*.*2[、.]|改稿|按现在修改后的版本|全量测试|后台跑|提交\s*main|重启\s*mem-broker|pytest|git\s+push|markdown|空间门控|射电",
    re.IGNORECASE,
)
_STATE_SECTION_KEY_RE = re.compile(r"^<!--\s*section_key:\s*(.+?)\s*-->$")
_WANDER_TAG_RE = re.compile(r"^(?:\[wander\]\s*)+", re.IGNORECASE)
_DEDUPE_CLEAN_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_USER_PREFIX_RE = re.compile(r"^(?:User:|\[[^\]/\n]+/用户\]:)\s*", re.IGNORECASE)
_ASSISTANT_SPLIT_RE = re.compile(r"\n(?:Assistant:|\[我/[^\]:\n]+\]:)", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_RHYTHM_DAY_CUTOFF_HOUR = 5


def resolve_impulse_persona(config: AppConfig | None = None) -> dict[str, Any]:
    """从 config.memory.persona 提取解耦后的人格配置；缺失时按 profile 安全兜底。"""
    mem = getattr(config, "memory", None) if config is not None else None
    persona = getattr(mem, "persona", None) if mem is not None else None
    prof = str(getattr(mem, "profile", "") or "").strip()
    fallback_name = prof.capitalize() if prof and prof.lower() not in ("default", "work") else "Assistant"

    if persona is not None:
        enabled = bool(getattr(persona, "enabled", True))
        agent_name = str(getattr(persona, "agent_name", "") or "").strip() or fallback_name
        self_pronoun = str(getattr(persona, "self_pronoun", "我") or "我")
        user_chat_pronoun = str(getattr(persona, "user_chat_pronoun", "你") or "你")
        user_diary_label = str(getattr(persona, "user_diary_label", "他") or "他")
        raw_forbidden = getattr(persona, "forbidden_self_pronouns", ())
        forbidden = tuple(str(x).strip() for x in (raw_forbidden or ()) if str(x).strip())
        casual_style = str(
            getattr(persona, "casual_channel_style", "")
            or "自然松弛的熟人短消息口语，不端架子，不写播报腔"
        )
        compile_fn = getattr(persona, "compile_forbidden_self_re", None)
        if not enabled:
            forbidden_re = None
        elif callable(compile_fn):
            forbidden_re = compile_fn()
        else:
            forbidden_re = (
                re.compile("|".join(re.escape(x) for x in forbidden))
                if forbidden
                else None
            )
    else:
        enabled = True
        agent_name = fallback_name
        self_pronoun = "我"
        user_chat_pronoun = "你"
        user_diary_label = "他"
        forbidden = ("她",)
        casual_style = "自然松弛的熟人短消息口语，不端架子，不写播报腔"
        forbidden_re = re.compile(r"她")

    escaped_self = re.escape(self_pronoun)
    assistant_split_re = (
        _ASSISTANT_SPLIT_RE
        if self_pronoun == "我"
        else re.compile(rf"\n(?:Assistant:|\[(?:我|{escaped_self})/[^\]:\n]+\]:)", re.IGNORECASE)
    )
    return {
        "enabled": enabled,
        "agent_name": agent_name,
        "self_pronoun": self_pronoun,
        "user_chat_pronoun": user_chat_pronoun,
        "user_diary_label": user_diary_label,
        "forbidden_self_pronouns": forbidden,
        "forbidden_re": forbidden_re,
        "casual_channel_style": casual_style,
        "assistant_split_re": assistant_split_re,
    }


def _rhythm_date(local_dt: dt.datetime) -> dt.date:
    if local_dt.hour < _RHYTHM_DAY_CUTOFF_HOUR:
        return local_dt.date() - dt.timedelta(days=1)
    return local_dt.date()


def render_relative_time(
    occurred_at_us: int,
    now_utc: dt.datetime,
    tz: dt.tzinfo | None = None,
) -> str:
    """按 05:00 作息日边界动态渲染出口时刻的相对时间标签。"""
    try:
        occ_us = int(occurred_at_us or 0)
    except (TypeError, ValueError):
        return ""
    if occ_us <= 0:
        return ""

    now_dt = ensure_utc(now_utc)
    occ_utc = dt.datetime.fromtimestamp(occ_us / 1_000_000, tz=dt.timezone.utc)
    local_now = now_dt.astimezone(tz) if tz is not None else now_dt.astimezone()
    local_occ = occ_utc.astimezone(tz) if tz is not None else occ_utc.astimezone()

    delta_sec = max(0.0, (now_dt - occ_utc).total_seconds())
    if delta_sec < 40 * 60:
        return "刚才"

    now_rday = _rhythm_date(local_now)
    occ_rday = _rhythm_date(local_occ)
    day_diff = (now_rday - occ_rday).days
    h = local_occ.hour

    if day_diff <= 0:
        if 5 <= h < 12:
            return "今天上午"
        if 12 <= h < 18:
            return "今天下午"
        return "今晚"
    if day_diff == 1:
        if h >= 18 or h < 5:
            return "昨晚"
        return "昨天"
    if day_diff == 2:
        return "前天"
    return local_occ.strftime("%m-%d")


def render_impulse_summary(
    bundle: dict[str, Any],
    *,
    topic_type: str = "",
    now_utc: dt.datetime,
    tz: dt.tzinfo | None = None,
) -> tuple[str, str]:
    """仅在发酵或取卡/预览出口时刻动态拼装相对时间与第二人称引述，绝不在入池时预烘焙。"""
    if not isinstance(bundle, dict):
        return "", ""
    occ_us = int(bundle.get("occurred_at_us") or 0)
    rel_time = render_relative_time(occ_us, now_utc, tz=tz) if occ_us > 0 else ""

    speaker_role = str(bundle.get("speaker_role") or "").strip().lower()
    raw_snippet = str(bundle.get("raw_snippet") or "").strip()
    channel_label = str(bundle.get("source_channel_label") or "").strip()

    if speaker_role == "user" and raw_snippet:
        time_part = rel_time or "之前"
        if channel_label:
            return f"你{time_part}在{channel_label}提过：「{raw_snippet}」", rel_time
        return f"你{time_part}提过：「{raw_snippet}」", rel_time

    if topic_type == "open_thread" and occ_us > 0:
        recap = str(bundle.get("thread_recap") or bundle.get("summary") or "").strip()
        if rel_time and recap:
            return f"[{rel_time}聊到一半] {recap}", rel_time
        return recap, rel_time

    if topic_type == "memory_echo" and occ_us > 0:
        body = raw_snippet or str(bundle.get("summary") or "").strip()
        entry_date = str(bundle.get("entry_date") or "").strip()
        if entry_date and rel_time and rel_time != entry_date[5:]:
            return f"[{entry_date} · {rel_time}] {body}", rel_time
        tag = rel_time or entry_date
        return (f"[{tag}] {body}" if tag else body), rel_time

    return str(bundle.get("summary") or "").strip(), rel_time


def classify_feedback_polarity(
    outcome: str,
    *,
    reply_text: str = "",
    note: str = "",
) -> str:
    """多维反馈极性分类：识别事实纠错与忙碌打扰，避免把长篇纠错当正向深聊加分。"""
    clean_outcome = str(outcome or "").strip().lower()
    sample = f"{reply_text or ''} {note or ''}".strip()
    if clean_outcome == "corrected" or (sample and _FEEDBACK_CORRECTION_RE.search(sample)):
        return "corrected"
    if clean_outcome == "bad_timing" or (sample and _FEEDBACK_BAD_TIMING_RE.search(sample)):
        return "bad_timing"
    if clean_outcome == "replied_deep":
        return "engaged_positive"
    if clean_outcome == "replied_brief":
        return "engaged_brief"
    if clean_outcome == "ignored":
        return "ignored"
    return "silent"


def _extract_cjk_ascii_bigrams(text: str) -> set[str]:
    sample = str(text or "").lower()
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(sample):
        if len(run) == 1:
            grams.add(run)
        else:
            for i in range(len(run) - 1):
                grams.add(run[i : i + 2])
    for tok in _ASCII_TOKEN_RE.findall(sample):
        grams.add(tok)
    return grams


def _bigram_containment(old_grams: set[str], candidate_text: str) -> float:
    if not old_grams:
        return 0.0
    cand_grams = _extract_cjk_ascii_bigrams(candidate_text)
    if not cand_grams:
        return 0.0
    denom = min(len(old_grams), len(cand_grams))
    if denom < 2:
        return 0.0
    overlap = len(old_grams & cand_grams)
    if overlap < 2:
        return 0.0
    return overlap / denom

IMPULSE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS impulse_pool (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_type TEXT NOT NULL,
    title TEXT NOT NULL,
    grounding TEXT NOT NULL,
    context_bundle_json TEXT NOT NULL,
    salience REAL NOT NULL DEFAULT 0.6,
    trigger_hint TEXT NOT NULL DEFAULT 'any',
    dedupe_hash TEXT NOT NULL,
    requires_casual INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at_us INTEGER NOT NULL,
    expires_at_us INTEGER NOT NULL,
    dispatched_at_us INTEGER,
    dispatched_channel TEXT,
    feedback_at_us INTEGER,
    feedback_note TEXT,
    opener_mode TEXT NOT NULL DEFAULT '',
    opener_category TEXT NOT NULL DEFAULT '',
    energy_level TEXT NOT NULL DEFAULT 'light',
    fermented_at_us INTEGER,
    dispatched_text TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_impulse_status_exp
    ON impulse_pool(status, expires_at_us);
CREATE INDEX IF NOT EXISTS idx_impulse_dedupe
    ON impulse_pool(dedupe_hash, created_at_us);
CREATE INDEX IF NOT EXISTS idx_impulse_dispatched
    ON impulse_pool(dispatched_at_us DESC);

CREATE TABLE IF NOT EXISTS ongoing_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'state',
    mention_count INTEGER NOT NULL DEFAULT 0,
    last_mentioned_us INTEGER NOT NULL DEFAULT 0,
    created_at_us INTEGER NOT NULL,
    updated_at_us INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_threads_stage_updated
    ON ongoing_threads(stage, updated_at_us DESC);

CREATE TABLE IF NOT EXISTS topic_feedback (
    topic_type TEXT PRIMARY KEY,
    weight REAL NOT NULL DEFAULT 1.0,
    positive_count INTEGER NOT NULL DEFAULT 0,
    neutral_count INTEGER NOT NULL DEFAULT 0,
    negative_count INTEGER NOT NULL DEFAULT 0,
    last_dispatched_us INTEGER NOT NULL DEFAULT 0,
    last_feedback_us INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS opener_feedback (
    opener_mode TEXT PRIMARY KEY,
    weight REAL NOT NULL DEFAULT 1.0,
    positive_count INTEGER NOT NULL DEFAULT 0,
    neutral_count INTEGER NOT NULL DEFAULT 0,
    negative_count INTEGER NOT NULL DEFAULT 0,
    last_dispatched_us INTEGER NOT NULL DEFAULT 0,
    last_feedback_us INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS slot_timing_backoff (
    hour_slot INTEGER PRIMARY KEY,
    penalty_until_us INTEGER NOT NULL DEFAULT 0,
    backoff_count INTEGER NOT NULL DEFAULT 0,
    updated_at_us INTEGER NOT NULL DEFAULT 0
);
"""


def _norm_dedupe_hash(topic_type: str, text: str) -> str:
    clean = _DEDUPE_CLEAN_RE.sub("", str(text or "")).lower()[:160]
    raw = f"{topic_type}:{clean}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _make_thread_slug(text: str) -> str:
    clean = _DEDUPE_CLEAN_RE.sub("", str(text or "")).lower()
    head = clean[:18] or "thread"
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]
    return f"{head}-{digest}"


def _clean_snippet(text: str, max_chars: int = 120) -> str:
    body = _WANDER_TAG_RE.sub("", str(text or "").strip())
    body = " ".join(body.split()).strip()
    if len(body) <= max_chars:
        return body
    return body[: max_chars - 1].rstrip() + "…"


def _extract_state_slots(config: AppConfig) -> dict[str, str]:
    """解析 STATE.md 中的受管槽位（剥离 > 已废止 行）。"""
    path = config.profile_dir / "20_LongTerm" / "Entities" / "STATE.md"
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    slots: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### ") or stripped.startswith("## "):
            if current_key and buf:
                slots[current_key] = "\n".join(buf).strip()
            current_key, buf = None, []
            continue
        m = _STATE_SECTION_KEY_RE.match(stripped)
        if m:
            current_key = m.group(1).strip()
            continue
        if current_key:
            if not stripped.startswith("> 已废止"):
                buf.append(line)
    if current_key and buf:
        slots[current_key] = "\n".join(buf).strip()
    return {k: v.strip() for k, v in slots.items() if v.strip()}


def _search_related_background(
    config: AppConfig,
    seed_text: str,
    *,
    exclude_diary_id: int | None = None,
    can_casual: bool = True,
    limit: int = 2,
) -> list[str]:
    """在后台用 FTS5 静默检索 1-2 条相关历史背景（公私账 + 长期记忆），绝不出现在前台会话。"""
    db_path = config.broker.db_path
    if not db_path.is_file():
        return []
    seg = segment_for_index(seed_text)
    tokens = list(dict.fromkeys(tok for tok in seg.split() if len(tok) >= 2))[:24]
    if not tokens:
        return []
    fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens)
    out: list[str] = []
    try:
        with connect_db(db_path) as conn:
            # 1) 查日记表关联条目
            diary_rows = conn.execute(
                """
                SELECT d.id, d.entry_date, d.ledger, d.content
                FROM diary_fts f
                JOIN diary_entries d ON d.id = CAST(f.entry_id AS INTEGER)
                WHERE diary_fts MATCH ?
                ORDER BY bm25(diary_fts)
                LIMIT 6
                """,
                (fts_query,),
            ).fetchall()
            for r in diary_rows:
                if exclude_diary_id is not None and int(r["id"]) == exclude_diary_id:
                    continue
                if str(r["ledger"]) == "private" and config.memory.diary_gate and not can_casual:
                    continue
                content = _clean_snippet(str(r["content"] or ""), 90)
                if not content or _META_NOISE_RE.search(content):
                    continue
                out.append(f"[{r['entry_date']} {r['ledger']}] {content}")
                if len(out) >= limit:
                    return out

            # 2) 补查长期笔记摘要
            note_rows = conn.execute(
                """
                SELECT DISTINCT n.title, n.path, c.text
                FROM chunks_fts f
                JOIN chunks c ON c.id = f.rowid
                JOIN notes n ON n.id = c.note_id
                WHERE chunks_fts MATCH ?
                  AND n.path NOT LIKE '90_Archive/%'
                  AND n.path NOT LIKE '%BOX.md'
                ORDER BY bm25(chunks_fts)
                LIMIT 3
                """,
                (fts_query,),
            ).fetchall()
            for r in note_rows:
                snippet = _clean_snippet(str(r["text"] or ""), 85)
                if not snippet:
                    continue
                out.append(f"[记忆:{r['title']}] {snippet}")
                if len(out) >= limit:
                    return out
    except Exception:  # noqa: BLE001
        _LOGGER.debug("impulse background lookup failed (ignored)", exc_info=True)
    return out


class ImpulseStore:
    """念头池、持续个人线索与话题反馈权重的耐久 SQLite 存储。"""

    def __init__(self, db_path: Path, *, clock: Clock | None = None) -> None:
        self.db_path = Path(db_path)
        self.clock: Clock = clock or SystemClock()
        self._init_db()

    @classmethod
    def from_app_config(cls, config: AppConfig, *, clock: Clock | None = None) -> ImpulseStore:
        db_path = config.broker.state_dir / f"{config.memory.profile}_impulse.db"
        return cls(db_path, clock=clock)

    @contextlib.contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        iso = "IMMEDIATE" if immediate else ""
        conn = sqlite3.connect(str(self.db_path), isolation_level=iso)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA wal_autocheckpoint=200;")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect(immediate=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(IMPULSE_SCHEMA_SQL)
            # 幂等迁移旧库：补齐新增列
            existing_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(impulse_pool)").fetchall()
            }
            migrations = (
                ("opener_mode", "TEXT NOT NULL DEFAULT ''"),
                ("opener_category", "TEXT NOT NULL DEFAULT ''"),
                ("energy_level", "TEXT NOT NULL DEFAULT 'light'"),
                ("fermented_at_us", "INTEGER"),
                ("dispatched_text", "TEXT NOT NULL DEFAULT ''"),
            )
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE impulse_pool ADD COLUMN {col_name} {col_def}")

    def _now_us(self, now_utc: dt.datetime | None = None) -> int:
        return dt_to_us(ensure_utc(now_utc or self.clock.now_utc()))

    # ── 过期清理与入池 ──────────────────────────────────────────────────────────

    def expire_stale(self, *, now_utc: dt.datetime | None = None) -> int:
        now_us = self._now_us(now_utc)
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE impulse_pool SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at_us <= ?",
                (now_us,),
            )
            return int(cur.rowcount or 0)

    def enqueue_impulse(
        self,
        *,
        topic_type: str,
        title: str,
        grounding: str,
        context_bundle: dict[str, Any],
        salience: float = 0.65,
        trigger_hint: str = "any",
        ttl_hours: float = 36.0,
        requires_casual: bool = False,
        dedupe_window_days: int = 7,
        opener_mode: str = "",
        energy_level: str = "",
        now_utc: dt.datetime | None = None,
    ) -> int | None:
        """去重入池；若 7 天内已有相同指纹或相同 grounding 的卡片，返回 None。"""
        if topic_type not in VALID_TOPIC_TYPES:
            raise ValueError(f"unsupported topic_type: {topic_type!r}")
        clean_title = _clean_snippet(title, 80)
        if not clean_title:
            return None

        resolved_mode, meta = resolve_opener_meta(opener_mode, topic_type)
        resolved_category = meta["category"]
        resolved_energy = (
            energy_level.strip().lower()
            if str(energy_level or "").strip().lower() in VALID_ENERGY_LEVELS
            else meta["energy_level"]
        )

        now_us = self._now_us(now_utc)
        expires_us = now_us + int(max(1.0, ttl_hours) * 3600 * 1_000_000)
        cutoff_us = now_us - int(max(1, dedupe_window_days) * 86400 * 1_000_000)
        dedupe_hash = _norm_dedupe_hash(topic_type, f"{clean_title} {context_bundle.get('summary', '')}")
        clamped_salience = max(0.05, min(1.0, float(salience)))

        with self._connect(immediate=True) as conn:
            dup = conn.execute(
                """
                SELECT id FROM impulse_pool
                WHERE created_at_us >= ?
                  AND (dedupe_hash = ? OR (grounding = ? AND grounding != ''))
                LIMIT 1
                """,
                (cutoff_us, dedupe_hash, str(grounding or "")),
            ).fetchone()
            if dup is not None:
                return None

            cur = conn.execute(
                """
                INSERT INTO impulse_pool (
                    topic_type, title, grounding, context_bundle_json,
                    salience, trigger_hint, dedupe_hash, requires_casual,
                    status, created_at_us, expires_at_us,
                    opener_mode, opener_category, energy_level
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    topic_type,
                    clean_title,
                    str(grounding or ""),
                    json.dumps(context_bundle, ensure_ascii=False),
                    clamped_salience,
                    str(trigger_hint or "any"),
                    dedupe_hash,
                    1 if requires_casual else 0,
                    now_us,
                    expires_us,
                    resolved_mode,
                    resolved_category,
                    resolved_energy,
                ),
            )
            return int(cur.lastrowid or 0)

    # ── 持续个人线索（Ongoing Threads） ─────────────────────────────────────────

    def upsert_thread(
        self,
        *,
        title: str,
        summary: str,
        slug: str | None = None,
        stage: str = "active",
        source: str = "state",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if stage not in VALID_THREAD_STAGES:
            raise ValueError(f"unsupported thread stage: {stage!r}")
        clean_title = _clean_snippet(title, 60)
        clean_summary = _clean_snippet(summary, 240)
        resolved_slug = (slug or "").strip() or _make_thread_slug(clean_title)
        now_us = self._now_us(now_utc)

        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM ongoing_threads WHERE slug = ?",
                (resolved_slug,),
            ).fetchone()
            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO ongoing_threads (
                        slug, title, summary, stage, source,
                        mention_count, last_mentioned_us, created_at_us, updated_at_us
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (resolved_slug, clean_title, clean_summary, stage, source, now_us, now_us),
                )
                row_id = int(cur.lastrowid or 0)
            else:
                # 自动同步（state/wander）不复活已手动 resolved 的线索
                next_stage = existing["stage"]
                if source == "manual" or existing["stage"] != "resolved":
                    next_stage = stage
                conn.execute(
                    """
                    UPDATE ongoing_threads
                    SET title = ?, summary = ?, stage = ?, updated_at_us = ?
                    WHERE slug = ?
                    """,
                    (clean_title, clean_summary, next_stage, now_us, resolved_slug),
                )
                row_id = int(existing["id"])
            row = conn.execute("SELECT * FROM ongoing_threads WHERE id = ?", (row_id,)).fetchone()
            return dict(row) if row is not None else {}

    def list_threads(self, *, active_only: bool = True, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT * FROM ongoing_threads WHERE stage != 'resolved' "
                    "ORDER BY last_mentioned_us ASC, updated_at_us DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ongoing_threads ORDER BY updated_at_us DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]

    # ── 话题与发起模式双维反馈权重、防重调度 ────────────────────────────────────

    def _get_topic_weights(self, conn: sqlite3.Connection) -> dict[str, float]:
        rows = conn.execute("SELECT topic_type, weight FROM topic_feedback").fetchall()
        return {str(r["topic_type"]): float(r["weight"]) for r in rows}

    def _get_opener_weights(self, conn: sqlite3.Connection) -> dict[str, float]:
        rows = conn.execute("SELECT opener_mode, weight FROM opener_feedback").fetchall()
        return {str(r["opener_mode"]): float(r["weight"]) for r in rows}

    def _recent_dispatched_types(self, conn: sqlite3.Connection, limit: int = 3) -> list[str]:
        rows = conn.execute(
            """
            SELECT topic_type FROM impulse_pool
            WHERE status IN ('dispatched', 'replied_deep', 'replied_brief', 'ignored', 'corrected', 'bad_timing')
              AND dispatched_at_us IS NOT NULL
            ORDER BY dispatched_at_us DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(r["topic_type"]) for r in rows]

    def _recent_dispatched_modes(
        self,
        conn: sqlite3.Connection,
        limit: int = 4,
    ) -> list[tuple[str, str]]:
        rows = conn.execute(
            """
            SELECT topic_type, opener_mode, opener_category FROM impulse_pool
            WHERE status IN ('dispatched', 'replied_deep', 'replied_brief', 'ignored', 'corrected', 'bad_timing')
              AND dispatched_at_us IS NOT NULL
            ORDER BY dispatched_at_us DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        out: list[tuple[str, str]] = []
        for r in rows:
            mode, meta = resolve_opener_meta(r["opener_mode"], str(r["topic_type"] or ""))
            cat = str(r["opener_category"] or "") or meta["category"]
            out.append((mode, cat))
        return out

    def _recent_sent_texts_conn(self, conn: sqlite3.Connection, limit: int = 3) -> list[str]:
        rows = conn.execute(
            """
            SELECT dispatched_text FROM impulse_pool
            WHERE dispatched_text IS NOT NULL AND TRIM(dispatched_text) != ''
              AND status IN ('dispatched', 'replied_deep', 'replied_brief', 'ignored', 'corrected', 'bad_timing')
            ORDER BY dispatched_at_us DESC, id DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [str(r["dispatched_text"]).strip() for r in rows if str(r["dispatched_text"] or "").strip()]

    def recent_sent_texts(self, limit: int = 3) -> list[str]:
        """返回最近实际发出的单条主动消息正文（供反重复镜子使用）。"""
        with self._connect() as conn:
            return self._recent_sent_texts_conn(conn, limit=limit)

    def recent_dispatched_modes(self, limit: int = 4) -> list[tuple[str, str]]:
        """返回最近发出的 (opener_mode, opener_category) 列表。"""
        with self._connect() as conn:
            return self._recent_dispatched_modes(conn, limit=limit)

    def record_sent(
        self,
        *,
        impulse_id: int,
        sent_text: str,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """记录前台实际发出的单条消息正文（150s 确认非 NO_REPLY 后立刻落盘）。"""
        clean = _clean_snippet(sent_text, 240)
        if not clean:
            return {"ok": False, "error": "empty_sent_text", "impulse_id": int(impulse_id)}
        now_us = self._now_us(now_utc)
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, dispatched_at_us FROM impulse_pool WHERE id = ?",
                (int(impulse_id),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found", "impulse_id": int(impulse_id)}
            conn.execute(
                """
                UPDATE impulse_pool
                SET dispatched_text = ?,
                    dispatched_at_us = COALESCE(dispatched_at_us, ?)
                WHERE id = ?
                """,
                (clean, now_us, int(impulse_id)),
            )
            return {"ok": True, "impulse_id": int(impulse_id), "sent_text": clean}

    def list_unfermented_pending(
        self,
        *,
        limit: int = 2,
        now_utc: dt.datetime | None = None,
    ) -> list[dict[str, Any]]:
        """列出高分未发酵的 pending 卡片（供后台发酵模块消费，出口动态渲染相对时间）。"""
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        now_us = dt_to_us(now_dt)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM impulse_pool
                WHERE status = 'pending'
                  AND expires_at_us > ?
                  AND fermented_at_us IS NULL
                ORDER BY salience DESC, created_at_us DESC
                LIMIT ?
                """,
                (now_us, max(1, int(limit))),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    bundle = json.loads(str(r["context_bundle_json"] or "{}"))
                    if not isinstance(bundle, dict):
                        bundle = {}
                except json.JSONDecodeError:
                    bundle = {}
                t_type = str(r["topic_type"])
                rendered_summary, rel_time = render_impulse_summary(
                    bundle,
                    topic_type=t_type,
                    now_utc=now_dt,
                )
                view_bundle = dict(bundle)
                if rendered_summary:
                    view_bundle["summary"] = rendered_summary
                if rel_time:
                    view_bundle["relative_time"] = rel_time
                mode, meta = resolve_opener_meta(r["opener_mode"], t_type)
                out.append({
                    "id": int(r["id"]),
                    "topic_type": t_type,
                    "title": str(r["title"]),
                    "grounding": str(r["grounding"]),
                    "context_bundle": view_bundle,
                    "salience": float(r["salience"]),
                    "trigger_hint": str(r["trigger_hint"]),
                    "opener_mode": mode,
                    "opener_category": str(r["opener_category"] or "") or meta["category"],
                    "energy_level": str(r["energy_level"] or "") or meta["energy_level"],
                })
            return out

    def count_fermented_today(self, *, now_utc: dt.datetime | None = None) -> int:
        """统计本机今日已完成发酵的卡片数（用于日配额硬顶）。"""
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        local_now = now_dt.astimezone()
        start_local = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_us = dt_to_us(start_local.astimezone(dt.timezone.utc))
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM impulse_pool WHERE fermented_at_us >= ?",
                (start_us,),
            ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0

    def apply_fermentation(
        self,
        *,
        impulse_id: int,
        opener_mode: str,
        energy_level: str,
        fermented: dict[str, Any],
        now_utc: dt.datetime | None = None,
    ) -> bool:
        """把后台发酵产物写回 impulse_pool 与 context_bundle_json。"""
        now_us = self._now_us(now_utc)
        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT topic_type, context_bundle_json FROM impulse_pool WHERE id = ?",
                (int(impulse_id),),
            ).fetchone()
            if row is None:
                return False
            resolved_mode, meta = resolve_opener_meta(opener_mode, str(row["topic_type"] or ""))
            resolved_energy = (
                energy_level.strip().lower()
                if str(energy_level or "").strip().lower() in VALID_ENERGY_LEVELS
                else meta["energy_level"]
            )
            try:
                bundle = json.loads(str(row["context_bundle_json"] or "{}"))
                if not isinstance(bundle, dict):
                    bundle = {}
            except json.JSONDecodeError:
                bundle = {}
            bundle["fermented"] = dict(fermented)
            conn.execute(
                """
                UPDATE impulse_pool
                SET opener_mode = ?,
                    opener_category = ?,
                    energy_level = ?,
                    fermented_at_us = ?,
                    context_bundle_json = ?
                WHERE id = ?
                """,
                (
                    resolved_mode,
                    meta["category"],
                    resolved_energy,
                    now_us,
                    json.dumps(bundle, ensure_ascii=False),
                    int(impulse_id),
                ),
            )
            return True

    def _get_slot_backoff_multiplier(self, conn: sqlite3.Connection, local_hour: int, now_us: int) -> float:
        row = conn.execute(
            "SELECT penalty_until_us, backoff_count FROM slot_timing_backoff WHERE hour_slot = ?",
            (int(local_hour) % 24,),
        ).fetchone()
        if row is None or int(row["penalty_until_us"] or 0) <= now_us:
            return 1.0
        cnt = max(1, int(row["backoff_count"] or 1))
        return max(0.35, round(0.70 ** min(3, cnt), 3))

    def _score_candidate(
        self,
        row: sqlite3.Row,
        *,
        now_us: int,
        local_hour: int,
        user_state: str,
        weights: dict[str, float],
        opener_weights: dict[str, float],
        recent_types: list[str],
        recent_modes: list[tuple[str, str]],
        rhythm_profile: dict[str, Any] | None = None,
        slot_backoff_mult: float = 1.0,
    ) -> tuple[float, dict[str, float]]:
        topic_type = str(row["topic_type"])
        salience = float(row["salience"])
        type_weight = weights.get(topic_type, 1.0)
        opener_mode, meta = resolve_opener_meta(row["opener_mode"], topic_type)
        opener_category = str(row["opener_category"] or "") or meta["category"]
        energy_level = str(row["energy_level"] or "") or meta["energy_level"]
        opener_weight = opener_weights.get(opener_mode, 1.0)

        # 维度 1：topic_type 机械防窄冷却
        if recent_types and recent_types[0] == topic_type:
            diversity_penalty = 0.20
        elif topic_type in recent_types:
            diversity_penalty = 0.50
        else:
            diversity_penalty = 1.15

        # 维度 2：opener_mode 与大类双维防重冷却（窗口 4）
        recent_mode_names = [m for m, _c in recent_modes]
        recent_cats = [c for _m, c in recent_modes]
        if recent_mode_names and recent_mode_names[0] == opener_mode:
            opener_diversity = 0.15
        elif opener_mode in recent_mode_names:
            opener_diversity = 0.45
        elif opener_category in recent_cats[:2]:
            opener_diversity = 0.70
        elif opener_category not in recent_cats:
            opener_diversity = 1.15
        else:
            opener_diversity = 1.0

        # 时效新鲜度
        created_us = int(row["created_at_us"])
        expires_us = int(row["expires_at_us"])
        span = max(1, expires_us - created_us)
        remaining_ratio = max(0.0, min(1.0, (expires_us - now_us) / span))
        freshness = 0.75 + 0.25 * remaining_ratio

        # 时段与用户状态适配矩阵（优先使用动态作息画像）
        hint = str(row["trigger_hint"] or "any").lower()
        period_bonus = slot_match_multiplier(
            hint,
            profile=rhythm_profile,
            local_hour=local_hour,
            user_state=user_state,
        )

        if user_state == "post_work":
            if energy_level == "deep" or opener_mode in ("mini_game", "casual_ask"):
                period_bonus *= 0.30
            elif opener_mode in ("gentle_check", "warm_care", "playful_poke", "micro_moment"):
                period_bonus *= 1.25
        else:
            cur_slot = str((rhythm_profile or {}).get("current_slot") or "")
            is_late = cur_slot in ("late_evening", "sleep") if cur_slot else (local_hour >= 22 or local_hour < 2)
            is_day = cur_slot in ("morning", "lunch", "afternoon") if cur_slot else (9 <= local_hour < 19)
            if is_late:
                if opener_category == "D_reflective" or opener_mode == "weird_thought":
                    period_bonus *= 1.20
                elif opener_mode == "mini_game":
                    period_bonus *= 0.65
            elif is_day:
                if opener_mode == "quiet_musing":
                    period_bonus *= 0.35
                elif opener_category in ("A_interactive", "B_daily"):
                    period_bonus *= 1.12

        ferment_bonus = 1.18 if row["fermented_at_us"] is not None else 1.0
        eff_period_bonus = period_bonus * slot_backoff_mult
        score = round(
            salience
            * type_weight
            * opener_weight
            * diversity_penalty
            * opener_diversity
            * freshness
            * eff_period_bonus
            * ferment_bonus,
            4,
        )
        breakdown = {
            "salience": round(salience, 3),
            "type_weight": round(type_weight, 3),
            "opener_weight": round(opener_weight, 3),
            "diversity_penalty": round(diversity_penalty, 3),
            "opener_diversity": round(opener_diversity, 3),
            "freshness": round(freshness, 3),
            "period_bonus": round(eff_period_bonus, 3),
            "ferment_bonus": round(ferment_bonus, 3),
        }
        return score, breakdown

    def pick_next(
        self,
        *,
        channel: str = "",
        user_state: str = "idle",
        allow_casual: bool = True,
        claim: bool = True,
        min_score: float = 0.20,
        rhythm_profile: dict[str, Any] | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        """按综合动机分数挑选下一张最合适的念头卡片。"""
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        now_us = dt_to_us(now_dt)
        local_hour = now_dt.astimezone().hour

        with self._connect(immediate=claim) as conn:
            conn.execute(
                "UPDATE impulse_pool SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at_us <= ?",
                (now_us,),
            )
            if allow_casual:
                rows = conn.execute(
                    "SELECT * FROM impulse_pool WHERE status = 'pending' AND expires_at_us > ?",
                    (now_us,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM impulse_pool "
                    "WHERE status = 'pending' AND expires_at_us > ? AND requires_casual = 0",
                    (now_us,),
                ).fetchall()

            if not rows:
                return None

            weights = self._get_topic_weights(conn)
            opener_weights = self._get_opener_weights(conn)
            recent_types = self._recent_dispatched_types(conn, limit=3)
            recent_modes = self._recent_dispatched_modes(conn, limit=4)
            slot_backoff_mult = self._get_slot_backoff_multiplier(conn, local_hour, now_us)

            scored: list[tuple[float, dict[str, float], sqlite3.Row]] = []
            for r in rows:
                score, breakdown = self._score_candidate(
                    r,
                    now_us=now_us,
                    local_hour=local_hour,
                    user_state=user_state,
                    weights=weights,
                    opener_weights=opener_weights,
                    recent_types=recent_types,
                    recent_modes=recent_modes,
                    rhythm_profile=rhythm_profile,
                    slot_backoff_mult=slot_backoff_mult,
                )
                if score >= min_score:
                    scored.append((score, breakdown, r))

            if not scored:
                return None

            scored.sort(key=lambda item: (item[0], int(item[2]["created_at_us"])), reverse=True)
            best_score, best_breakdown, best_row = scored[0]
            card_id = int(best_row["id"])
            topic_type = str(best_row["topic_type"])
            grounding = str(best_row["grounding"] or "")
            opener_mode, meta = resolve_opener_meta(best_row["opener_mode"], topic_type)
            opener_category = str(best_row["opener_category"] or "") or meta["category"]
            energy_level = str(best_row["energy_level"] or "") or meta["energy_level"]

            if claim:
                conn.execute(
                    """
                    UPDATE impulse_pool
                    SET status = 'dispatched', dispatched_at_us = ?, dispatched_channel = ?
                    WHERE id = ?
                    """,
                    (now_us, str(channel or ""), card_id),
                )
                conn.execute(
                    """
                    INSERT INTO topic_feedback (topic_type, weight, last_dispatched_us)
                    VALUES (?, 1.0, ?)
                    ON CONFLICT(topic_type) DO UPDATE SET last_dispatched_us = excluded.last_dispatched_us
                    """,
                    (topic_type, now_us),
                )
                conn.execute(
                    """
                    INSERT INTO opener_feedback (opener_mode, weight, last_dispatched_us)
                    VALUES (?, 1.0, ?)
                    ON CONFLICT(opener_mode) DO UPDATE SET last_dispatched_us = excluded.last_dispatched_us
                    """,
                    (opener_mode, now_us),
                )
                if topic_type == "ongoing_thread" and grounding.startswith("thread:"):
                    slug = grounding.split(":", 1)[1]
                    conn.execute(
                        """
                        UPDATE ongoing_threads
                        SET mention_count = mention_count + 1, last_mentioned_us = ?, updated_at_us = ?
                        WHERE slug = ?
                        """,
                        (now_us, now_us, slug),
                    )

            try:
                bundle = json.loads(str(best_row["context_bundle_json"] or "{}"))
                if not isinstance(bundle, dict):
                    bundle = {}
            except json.JSONDecodeError:
                bundle = {}

            rendered_summary, rel_time = render_impulse_summary(
                bundle,
                topic_type=topic_type,
                now_utc=now_dt,
            )
            view_bundle = dict(bundle)
            if rendered_summary:
                view_bundle["summary"] = rendered_summary
            if rel_time:
                view_bundle["relative_time"] = rel_time

            fermented = view_bundle.get("fermented") if isinstance(view_bundle.get("fermented"), dict) else None
            recent_sent = self._recent_sent_texts_conn(conn, limit=3)

            return {
                "id": card_id,
                "topic_type": topic_type,
                "title": str(best_row["title"]),
                "grounding": grounding,
                "context_bundle": view_bundle,
                "salience": float(best_row["salience"]),
                "trigger_hint": str(best_row["trigger_hint"]),
                "opener_mode": opener_mode,
                "opener_category": opener_category,
                "opener_label": meta["label"],
                "energy_level": energy_level,
                "length_hint": meta["length_hint"],
                "mode_guidance": meta["guidance"],
                "fermented": fermented,
                "recent_sent_texts": recent_sent,
                "score": best_score,
                "score_breakdown": best_breakdown,
                "recent_dispatched_types": recent_types,
                "recent_dispatched_modes": [m for m, _c in recent_modes],
                "claimed": claim,
            }

    def record_feedback(
        self,
        *,
        impulse_id: int,
        outcome: str,
        note: str = "",
        reply_text: str = "",
        sent_text: str = "",
        thread_seed: dict[str, Any] | None = None,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """把真实互动结果写回念头池与双维权重（区分正向深聊、事实纠错、忙碌打扰、忽略与沉默）。"""
        if outcome not in VALID_FEEDBACK_OUTCOMES:
            raise ValueError(f"unsupported feedback outcome: {outcome!r}")
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        now_us = dt_to_us(now_dt)
        polarity = classify_feedback_polarity(outcome, reply_text=reply_text, note=note)
        effective_status = (
            "corrected"
            if polarity == "corrected"
            else ("bad_timing" if polarity == "bad_timing" else outcome)
        )
        clean_sent = _clean_snippet(sent_text, 240) if sent_text and outcome != "silent" else ""
        feedback_memo = _clean_snippet(f"{note} {reply_text}".strip(), 200)

        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, topic_type, opener_mode, status, grounding FROM impulse_pool WHERE id = ?",
                (int(impulse_id),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found", "impulse_id": impulse_id}

            topic_type = str(row["topic_type"])
            opener_mode, _meta = resolve_opener_meta(row["opener_mode"], topic_type)
            prev_status = str(row["status"] or "")
            # 幂等防重：同一张卡已结算过同态/终态反馈时，不再重复刷爆权重
            if prev_status in VALID_FEEDBACK_OUTCOMES:
                fb_cur = conn.execute(
                    "SELECT weight FROM topic_feedback WHERE topic_type = ?",
                    (topic_type,),
                ).fetchone()
                ofb_cur = conn.execute(
                    "SELECT weight FROM opener_feedback WHERE opener_mode = ?",
                    (opener_mode,),
                ).fetchone()
                return {
                    "ok": True,
                    "duplicate": True,
                    "impulse_id": int(impulse_id),
                    "topic_type": topic_type,
                    "opener_mode": opener_mode,
                    "outcome": prev_status,
                    "polarity": classify_feedback_polarity(prev_status),
                    "new_weight": float(fb_cur["weight"]) if fb_cur is not None else 1.0,
                    "new_opener_weight": float(ofb_cur["weight"]) if ofb_cur is not None else 1.0,
                }
            if clean_sent:
                conn.execute(
                    """
                    UPDATE impulse_pool
                    SET status = ?, feedback_at_us = ?, feedback_note = ?, dispatched_text = ?
                    WHERE id = ?
                    """,
                    (effective_status, now_us, feedback_memo, clean_sent, int(impulse_id)),
                )
            else:
                conn.execute(
                    """
                    UPDATE impulse_pool
                    SET status = ?, feedback_at_us = ?, feedback_note = ?
                    WHERE id = ?
                    """,
                    (effective_status, now_us, feedback_memo, int(impulse_id)),
                )

            # 1) 更新 topic_feedback 权重
            fb = conn.execute(
                "SELECT * FROM topic_feedback WHERE topic_type = ?",
                (topic_type,),
            ).fetchone()
            weight = float(fb["weight"]) if fb is not None else 1.0
            pos = int(fb["positive_count"]) if fb is not None else 0
            neu = int(fb["neutral_count"]) if fb is not None else 0
            neg = int(fb["negative_count"]) if fb is not None else 0

            if polarity == "engaged_positive":
                weight = round(min(1.80, weight + 0.12), 4)
                pos += 1
            elif polarity == "engaged_brief":
                weight = round(weight + (1.0 - weight) * 0.15, 4)
                neu += 1
            elif polarity == "corrected":
                weight = round(max(0.35, weight - 0.04), 4)
                neg += 1
            elif polarity == "bad_timing":
                neu += 1
            elif polarity == "ignored":
                weight = round(max(0.35, weight - 0.12), 4)
                neg += 1

            conn.execute(
                """
                INSERT INTO topic_feedback (
                    topic_type, weight, positive_count, neutral_count, negative_count,
                    last_dispatched_us, last_feedback_us
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(topic_type) DO UPDATE SET
                    weight = excluded.weight,
                    positive_count = excluded.positive_count,
                    neutral_count = excluded.neutral_count,
                    negative_count = excluded.negative_count,
                    last_feedback_us = excluded.last_feedback_us
                """,
                (topic_type, weight, pos, neu, neg, now_us),
            )

            # 2) 更新 opener_feedback 权重（钳制在 [0.45, 1.65] 保证探索率）
            ofb = conn.execute(
                "SELECT * FROM opener_feedback WHERE opener_mode = ?",
                (opener_mode,),
            ).fetchone()
            o_weight = float(ofb["weight"]) if ofb is not None else 1.0
            o_pos = int(ofb["positive_count"]) if ofb is not None else 0
            o_neu = int(ofb["neutral_count"]) if ofb is not None else 0
            o_neg = int(ofb["negative_count"]) if ofb is not None else 0

            if polarity == "engaged_positive":
                o_weight = round(min(1.65, o_weight + 0.10), 4)
                o_pos += 1
            elif polarity == "engaged_brief":
                o_weight = round(o_weight + (1.0 - o_weight) * 0.15, 4)
                o_neu += 1
            elif polarity == "corrected":
                o_weight = round(max(0.45, o_weight - 0.04), 4)
                o_neg += 1
            elif polarity == "bad_timing":
                o_neu += 1
            elif polarity == "ignored":
                o_weight = round(max(0.45, o_weight - 0.10), 4)
                o_neg += 1

            conn.execute(
                """
                INSERT INTO opener_feedback (
                    opener_mode, weight, positive_count, neutral_count, negative_count,
                    last_dispatched_us, last_feedback_us
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(opener_mode) DO UPDATE SET
                    weight = excluded.weight,
                    positive_count = excluded.positive_count,
                    neutral_count = excluded.neutral_count,
                    negative_count = excluded.negative_count,
                    last_feedback_us = excluded.last_feedback_us
                """,
                (opener_mode, o_weight, o_pos, o_neu, o_neg, now_us),
            )

            slot_backoff_recorded = False
            if polarity == "bad_timing":
                local_hour = now_dt.astimezone().hour % 24
                penalty_until_us = now_us + 7 * 86400 * 1_000_000
                conn.execute(
                    """
                    INSERT INTO slot_timing_backoff (hour_slot, penalty_until_us, backoff_count, updated_at_us)
                    VALUES (?, ?, 1, ?)
                    ON CONFLICT(hour_slot) DO UPDATE SET
                        penalty_until_us = excluded.penalty_until_us,
                        backoff_count = slot_timing_backoff.backoff_count + 1,
                        updated_at_us = excluded.updated_at_us
                    """,
                    (local_hour, penalty_until_us, now_us),
                )
                slot_backoff_recorded = True

        # 3) 仅真实正向深聊才反哺共同话题线索（纠错或忙碌打扰绝不写入 ongoing_threads）
        seeded_thread: dict[str, Any] | None = None
        if polarity == "engaged_positive" and isinstance(thread_seed, dict):
            seed_title = str(thread_seed.get("title") or "").strip()
            seed_summary = str(thread_seed.get("summary") or seed_title).strip()
            if len(seed_title) >= 4:
                seeded_thread = self.upsert_thread(
                    title=seed_title,
                    summary=seed_summary,
                    stage="active",
                    source="conversation",
                    now_utc=now_utc,
                )

        res: dict[str, Any] = {
            "ok": True,
            "impulse_id": int(impulse_id),
            "topic_type": topic_type,
            "opener_mode": opener_mode,
            "outcome": effective_status,
            "polarity": polarity,
            "new_weight": weight,
            "new_opener_weight": o_weight,
        }
        if slot_backoff_recorded:
            res["slot_backoff_recorded"] = True
        if seeded_thread:
            res["seeded_thread"] = seeded_thread
        return res

    def invalidate_by_retraction(
        self,
        *,
        note_path: str = "",
        section_key: str = "",
        old_text: str = "",
        now_utc: dt.datetime | None = None,
    ) -> int:
        """纠错/覆写级联失效：将引用被改写小节或与旧事实二元组包含率 >= 0.45 的待发念头标为 dropped。"""
        clean_path = str(note_path or "").replace("\\", "/").strip()
        clean_sec = str(section_key or "").strip()
        clean_old = " ".join(str(old_text or "").split()).strip()
        if not clean_path and not clean_sec and not clean_old:
            return 0

        note_stem = Path(clean_path).stem if clean_path else ""
        old_grams = _extract_cjk_ascii_bigrams(clean_old) if clean_old else set()
        now_us = self._now_us(now_utc)

        with self._connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT id, title, grounding, context_bundle_json
                FROM impulse_pool
                WHERE status IN ('pending', 'fermented')
                """
            ).fetchall()
            to_drop: list[int] = []
            for r in rows:
                cid = int(r["id"])
                title = str(r["title"] or "")
                grounding = str(r["grounding"] or "").replace("\\", "/")
                try:
                    bundle = json.loads(str(r["context_bundle_json"] or "{}"))
                    if not isinstance(bundle, dict):
                        bundle = {}
                except json.JSONDecodeError:
                    bundle = {}

                ferm = bundle.get("fermented") if isinstance(bundle.get("fermented"), dict) else {}
                spark = str(ferm.get("spark") or "")
                summary = str(bundle.get("summary") or "")
                raw_snip = str(bundle.get("raw_snippet") or "")
                bgs = [str(x) for x in (bundle.get("background") or []) if str(x).strip()]
                ref_note = str(bundle.get("note_path") or "").replace("\\", "/")
                ref_sec = str(bundle.get("section_key") or "").strip()

                matched = False
                if clean_path:
                    if clean_path in grounding or ref_note == clean_path:
                        matched = True
                    elif note_stem and not clean_sec and any(f"[记忆:{note_stem}]" in b for b in bgs):
                        matched = True
                if not matched and clean_sec:
                    if clean_sec in grounding or ref_sec == clean_sec:
                        matched = True
                    elif any(clean_sec in b for b in bgs):
                        matched = True
                if not matched and old_grams:
                    fields_to_check = [title, summary, raw_snip, spark, *bgs]
                    combined_text = " ".join(x for x in fields_to_check if x)
                    if any(_bigram_containment(old_grams, f_text) >= 0.45 for f_text in fields_to_check if f_text):
                        matched = True
                    elif _bigram_containment(old_grams, combined_text) >= 0.45:
                        matched = True

                if matched:
                    to_drop.append(cid)

            if to_drop:
                placeholders = ",".join("?" for _ in to_drop)
                conn.execute(
                    f"""
                    UPDATE impulse_pool
                    SET status = 'dropped',
                        feedback_at_us = ?,
                        feedback_note = 'dropped_by_correction'
                    WHERE id IN ({placeholders})
                    """,
                    (now_us, *to_drop),
                )
            return len(to_drop)

    def list_world_watch(self, *, limit: int = 10, days: int = 7) -> list[dict[str, Any]]:
        """列出近期自主上网看过的内容与我的想法（供 /auto seen 随时查看）。"""
        now_dt = ensure_utc(self.clock.now_utc())
        cutoff_us = dt_to_us(now_dt - dt.timedelta(days=max(1, int(days))))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, title, opener_mode, status, created_at_us, dispatched_at_us, context_bundle_json
                FROM impulse_pool
                WHERE topic_type = 'world_watch'
                  AND created_at_us >= ?
                ORDER BY created_at_us DESC, id DESC
                LIMIT ?
                """,
                (cutoff_us, max(1, min(30, int(limit)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                bundle = json.loads(str(r["context_bundle_json"] or "{}"))
                if not isinstance(bundle, dict):
                    bundle = {}
            except json.JSONDecodeError:
                bundle = {}
            ferm = bundle.get("fermented") if isinstance(bundle.get("fermented"), dict) else {}
            spark = str(ferm.get("spark") or bundle.get("summary") or "").strip()
            created_str = dt.datetime.fromtimestamp(int(r["created_at_us"]) / 1_000_000).strftime("%m-%d %H:%M")
            out.append({
                "id": int(r["id"]),
                "title": str(r["title"]),
                "spark": spark,
                "status": str(r["status"]),
                "is_news": bool(bundle.get("is_news")),
                "created_at": created_str,
                "shared": bool(r["dispatched_at_us"]),
            })
        return out

    def has_similar_recent_world_watch(
        self,
        title: str,
        spark: str,
        *,
        days: int = 3,
        threshold: float = 0.42,
        now_utc: dt.datetime | None = None,
    ) -> bool:
        """检查近 N 天是否已有高度相似的 world_watch 卡片（防止同一事件换媒体重复入池）。"""
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        cutoff_us = dt_to_us(now_dt - dt.timedelta(days=max(1, int(days))))

        def _bigrams(s: str) -> set[str]:
            clean = _DEDUPE_CLEAN_RE.sub("", str(s or "")).lower()
            if len(clean) < 2:
                return set()
            return {clean[i : i + 2] for i in range(len(clean) - 1)}

        cand_set = _bigrams(f"{title} {spark}")
        if len(cand_set) < 4:
            return False

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT title, context_bundle_json FROM impulse_pool
                WHERE topic_type = 'world_watch' AND created_at_us >= ?
                ORDER BY created_at_us DESC LIMIT 30
                """,
                (cutoff_us,),
            ).fetchall()
        for r in rows:
            try:
                bundle = json.loads(str(r["context_bundle_json"] or "{}"))
            except json.JSONDecodeError:
                bundle = {}
            ferm = bundle.get("fermented") if isinstance(bundle, dict) and isinstance(bundle.get("fermented"), dict) else {}
            other_text = f"{r['title']} {ferm.get('spark') or bundle.get('summary') or ''}"
            other_set = _bigrams(other_text)
            if not other_set:
                continue
            overlap = len(cand_set & other_set) / max(1, min(len(cand_set), len(other_set)))
            if overlap >= threshold:
                return True
        return False

    def snapshot(
        self,
        *,
        allow_casual: bool = True,
        limit: int = 12,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """返回当前念头池、活跃线索与双维反馈权重的透明快照（供 /auto pool 和排障使用）。"""
        self.expire_stale(now_utc=now_utc)
        now_us = self._now_us(now_utc)
        with self._connect() as conn:
            if allow_casual:
                pending_rows = conn.execute(
                    "SELECT * FROM impulse_pool WHERE status = 'pending' AND expires_at_us > ? "
                    "ORDER BY salience DESC, created_at_us DESC LIMIT ?",
                    (now_us, max(1, int(limit))),
                ).fetchall()
            else:
                pending_rows = conn.execute(
                    "SELECT * FROM impulse_pool "
                    "WHERE status = 'pending' AND expires_at_us > ? AND requires_casual = 0 "
                    "ORDER BY salience DESC, created_at_us DESC LIMIT ?",
                    (now_us, max(1, int(limit))),
                ).fetchall()

            recent_rows = conn.execute(
                "SELECT id, topic_type, opener_mode, title, status, dispatched_channel, dispatched_at_us "
                "FROM impulse_pool WHERE dispatched_at_us IS NOT NULL "
                "ORDER BY dispatched_at_us DESC LIMIT 6"
            ).fetchall()

            weights = [
                dict(r)
                for r in conn.execute(
                    "SELECT topic_type, weight, positive_count, neutral_count, negative_count "
                    "FROM topic_feedback ORDER BY weight DESC"
                ).fetchall()
            ]
            opener_weights = [
                dict(r)
                for r in conn.execute(
                    "SELECT opener_mode, weight, positive_count, neutral_count, negative_count "
                    "FROM opener_feedback ORDER BY weight DESC"
                ).fetchall()
            ]
            threads = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, slug, title, summary, stage, source, mention_count, updated_at_us "
                    "FROM ongoing_threads WHERE stage != 'resolved' "
                    "ORDER BY updated_at_us DESC LIMIT 8"
                ).fetchall()
            ]
            recent_sent = self._recent_sent_texts_conn(conn, limit=3)

            now_dt = ensure_utc(now_utc or self.clock.now_utc())
            pending: list[dict[str, Any]] = []
            for r in pending_rows:
                try:
                    bundle = json.loads(str(r["context_bundle_json"] or "{}"))
                    if not isinstance(bundle, dict):
                        bundle = {}
                except json.JSONDecodeError:
                    bundle = {}
                t_type = str(r["topic_type"])
                rendered_summary, rel_time = render_impulse_summary(
                    bundle,
                    topic_type=t_type,
                    now_utc=now_dt,
                )
                mode, meta = resolve_opener_meta(r["opener_mode"], t_type)
                ferm = bundle.get("fermented") if isinstance(bundle.get("fermented"), dict) else None
                pending.append({
                    "id": int(r["id"]),
                    "topic_type": t_type,
                    "opener_mode": mode,
                    "opener_category": str(r["opener_category"] or "") or meta["category"],
                    "energy_level": str(r["energy_level"] or "") or meta["energy_level"],
                    "is_fermented": bool(r["fermented_at_us"]),
                    "spark": str((ferm or {}).get("spark") or ""),
                    "title": str(r["title"]),
                    "grounding": str(r["grounding"]),
                    "salience": float(r["salience"]),
                    "trigger_hint": str(r["trigger_hint"]),
                    "summary": rendered_summary,
                    "relative_time": rel_time,
                    "background_count": len(bundle.get("background") or []),
                })

            return {
                "ok": True,
                "pending_count": len(pending),
                "pending": pending,
                "recent_dispatched": [dict(r) for r in recent_rows],
                "recent_sent_texts": recent_sent,
                "threads": threads,
                "topic_weights": weights,
                "opener_weights": opener_weights,
            }


# ── 后台静默策展器（Curator） ──────────────────────────────────────────────────


def _curate_ongoing_threads(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 STATE.md 与近期 [wander] 私账同步持续线索，并为久未提及的活跃线索入池。"""
    slots = _extract_state_slots(config)
    for slot_key in ("状态.念头", "状态.想添", "状态.这几天"):
        raw = slots.get(slot_key, "").strip()
        if not raw or _META_NOISE_RE.search(raw):
            continue
        if slot_key in ("状态.念头", "状态.想添"):
            # 念头/想添常并列多条，按句号/分号/换行拆成独立线索（最多 4 条），避免只捞第一句
            segments = [s.strip(" \t-•—") for s in re.split(r"[。！？；\n]+", raw) if s.strip(" \t-•—")]
            for seg in segments[:4]:
                if len(seg) >= 6:
                    store.upsert_thread(
                        title=seg,
                        summary=seg,
                        stage="active",
                        source="state",
                        now_utc=now_utc,
                    )
        else:
            first_sentence = re.split(r"[。！？\n]", raw, maxsplit=1)[0].strip()
            if len(first_sentence) >= 6:
                store.upsert_thread(
                    title=first_sentence,
                    summary=raw,
                    stage="active",
                    source="state",
                    now_utc=now_utc,
                )

    # 从近 7 天 [wander] 私账孵化新线索
    if can_casual or not config.memory.diary_gate:
        db_path = config.broker.db_path
        if db_path.is_file():
            cutoff_day = (now_utc.astimezone() - dt.timedelta(days=7)).strftime("%Y-%m-%d")
            try:
                with connect_db(db_path) as conn:
                    rows = conn.execute(
                        """
                        SELECT entry_date, content FROM diary_entries
                        WHERE ledger = 'private' AND kind = 'wander' AND entry_date >= ?
                        ORDER BY entry_date DESC, id DESC LIMIT 4
                        """,
                        (cutoff_day,),
                    ).fetchall()
                for r in rows:
                    body = _clean_snippet(str(r["content"] or ""), 180)
                    if not body or _META_NOISE_RE.search(body):
                        continue
                    title = re.split(r"[。！？\n]", body, maxsplit=1)[0].strip()
                    if len(title) >= 6:
                        store.upsert_thread(
                            title=title,
                            summary=f"[{r['entry_date']}] {body}",
                            stage="active",
                            source="wander",
                            now_utc=now_utc,
                        )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("curate ongoing_threads wander scan failed", exc_info=True)

    # 挑选距上次提及 >= 12 小时的活跃线索入池（最多 2 张）
    now_us = dt_to_us(now_utc)
    min_gap_us = 12 * 3600 * 1_000_000
    added = 0
    for thread in store.list_threads(active_only=True, limit=6):
        if now_us - int(thread.get("last_mentioned_us") or 0) < min_gap_us:
            continue
        title = str(thread["title"])
        summary = str(thread["summary"])
        bg = _search_related_background(config, title, can_casual=can_casual, limit=2)
        mention_cnt = int(thread.get("mention_count") or 0)
        card_id = store.enqueue_impulse(
            topic_type="ongoing_thread",
            title=title,
            grounding=f"thread:{thread['slug']}",
            context_bundle={
                "summary": summary,
                "background": bg,
                "thread_stage": str(thread["stage"]),
                "mention_count": mention_cnt,
            },
            salience=0.40 if mention_cnt >= 2 else 0.48,
            trigger_hint="idle",
            ttl_hours=72.0,
            requires_casual=(thread.get("source") == "wander"),
            now_utc=now_utc,
        )
        if card_id is not None:
            added += 1
            if added >= 2:
                break
    return added


def _curate_memory_echoes(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 diary_entries 捞取 3~14 天前的旧条目，并配 1-2 条后台关联背景，生成 memory_echo。"""
    db_path = config.broker.db_path
    if not db_path.is_file():
        return 0

    local_today = now_utc.astimezone().date()
    max_date = (local_today - dt.timedelta(days=3)).isoformat()
    min_date = (local_today - dt.timedelta(days=14)).isoformat()
    added = 0
    try:
        with connect_db(db_path) as conn:
            if can_casual or not config.memory.diary_gate:
                rows = conn.execute(
                    """
                    SELECT id, entry_date, time_hm, ledger, kind, content
                    FROM diary_entries
                    WHERE entry_date >= ? AND entry_date <= ?
                    ORDER BY CASE WHEN kind = 'wander' THEN 0 ELSE 1 END,
                             entry_date DESC, id DESC
                    LIMIT 60
                    """,
                    (min_date, max_date),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, entry_date, time_hm, ledger, kind, content
                    FROM diary_entries
                    WHERE ledger = 'public' AND entry_date >= ? AND entry_date <= ?
                    ORDER BY entry_date DESC, id DESC
                    LIMIT 60
                    """,
                    (min_date, max_date),
                ).fetchall()

        # 按年龄分桶（远旧 26–45 天 / 中旧 11–25 天 / 近旧 4–10 天），避免总捞最近 4–6 天的旧事
        buckets: dict[str, list[tuple[int, sqlite3.Row]]] = {"far": [], "mid": [], "near": []}
        for r in rows:
            body = _clean_snippet(str(r["content"] or ""), 150)
            if len(body) < 12 or _META_NOISE_RE.search(body) or _WORK_CMD_NOISE_RE.search(body):
                continue
            entry_date = str(r["entry_date"])
            try:
                age_days = max(1, (local_today - dt.date.fromisoformat(entry_date)).days)
            except ValueError:
                age_days = 7
            if age_days >= 26:
                buckets["far"].append((age_days, r))
            elif age_days >= 11:
                buckets["mid"].append((age_days, r))
            else:
                buckets["near"].append((age_days, r))

        # 每天确定性轮换各桶内起始偏移，交错从 far -> mid -> near 抽样
        day_seed = local_today.toordinal()
        ordered_candidates: list[tuple[int, sqlite3.Row]] = []
        bucket_lists: list[list[tuple[int, sqlite3.Row]]] = []
        for bname in ("far", "mid", "near"):
            items = buckets[bname]
            if not items:
                continue
            shift = day_seed % len(items)
            bucket_lists.append(items[shift:] + items[:shift])
        max_len = max((len(bl) for bl in bucket_lists), default=0)
        for i in range(max_len):
            for bl in bucket_lists:
                if i < len(bl):
                    ordered_candidates.append(bl[i])

        local_tz = now_utc.astimezone().tzinfo or dt.timezone.utc
        for _age_days, r in ordered_candidates:
            body = _clean_snippet(str(r["content"] or ""), 150)
            entry_date = str(r["entry_date"])
            raw_hm = str(r["time_hm"] or "").strip() if "time_hm" in r.keys() else ""
            occ_us = 0
            try:
                d_obj = dt.date.fromisoformat(entry_date)
                h_val, m_val = 12, 0
                if len(raw_hm) >= 5 and raw_hm[2] == ":":
                    h_val, m_val = int(raw_hm[:2]), int(raw_hm[3:5])
                occ_us = dt_to_us(dt.datetime(d_obj.year, d_obj.month, d_obj.day, h_val, m_val, tzinfo=local_tz))
            except (ValueError, TypeError):
                occ_us = 0
            bg = _search_related_background(
                config,
                body,
                exclude_diary_id=int(r["id"]),
                can_casual=can_casual,
                limit=2,
            )
            title = f"旧念头（{entry_date}）：{_clean_snippet(body, 42)}"
            card_id = store.enqueue_impulse(
                topic_type="memory_echo",
                title=title,
                grounding=f"diary:{r['ledger']}:{entry_date}:{r['id']}",
                context_bundle={
                    "occurred_at_us": occ_us,
                    "entry_date": entry_date,
                    "raw_snippet": body,
                    "summary": f"[{entry_date}] {body}",
                    "background": bg,
                    "ledger": str(r["ledger"]),
                },
                salience=0.56 if r["kind"] == "wander" else 0.52,
                trigger_hint="any",
                ttl_hours=48.0,
                requires_casual=(str(r["ledger"]) in ("private", "lifelog")),
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1
                if added >= 2:
                    break
    except Exception:  # noqa: BLE001
        _LOGGER.debug("curate memory_echoes failed", exc_info=True)
    return added


def _curate_open_threads(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从近 18 小时 QQ/Hermes 对话里识别「聊了一半停住 / 留了后话」的未完话题，供几小时后自然续问。"""
    proactive_db = config.proactive_db_path
    if not proactive_db.is_file():
        return 0

    now_us = dt_to_us(now_utc)
    cutoff_us = dt_to_us(now_utc - dt.timedelta(hours=18))
    min_pause_us = 45 * 60 * 1_000_000   # 停顿至少 45 分钟才算告一段落，不抢实时聊天
    cluster_gap_us = 35 * 60 * 1_000_000  # 相邻两轮间隔 >= 35 分钟切成独立话题段
    added = 0

    try:
        con = sqlite3.connect(f"file:{proactive_db.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT id, client, session_id, occurred_at_us, content
                FROM events
                WHERE event_kind = 'human_turn'
                  AND countable = 1
                  AND LOWER(client) LIKE 'hermes%'
                  AND occurred_at_us >= ?
                ORDER BY session_id ASC, occurred_at_us ASC, id ASC
                LIMIT 80
                """,
                (cutoff_us,),
            ).fetchall()
        finally:
            con.close()

        p_info = resolve_impulse_persona(config)
        assistant_split_re = p_info["assistant_split_re"]

        # 按 session_id 与 35 分钟静音间隔切分成对话片段
        clusters: list[list[tuple[int, int, str, str, str]]] = []
        last_sid = ""
        last_ts = 0
        for r in rows:
            raw = str(r["content"] or "").strip()
            if not raw or _META_NOISE_RE.search(raw):
                continue
            parts = assistant_split_re.split(raw, maxsplit=1)
            u_raw = _IMG_WRAP_RE.sub(" ", _USER_PREFIX_RE.sub("", parts[0])).strip()
            a_raw = parts[1].strip() if len(parts) > 1 else ""
            u_clean = _clean_snippet(_CODE_FENCE_RE.sub(" ", u_raw), 100)
            a_clean = _clean_snippet(_CODE_FENCE_RE.sub(" ", a_raw), 110)
            if not u_clean and not a_clean:
                continue
            sid = str(r["session_id"] or "")
            ts = int(r["occurred_at_us"] or 0)
            client_val = str(r["client"] or "hermes")
            if not clusters or sid != last_sid or (ts - last_ts) >= cluster_gap_us:
                clusters.append([])
            clusters[-1].append((int(r["id"]), ts, u_clean, a_clean, client_val))
            last_sid = sid
            last_ts = ts

        # 从最近到较早检查已停顿的片段（最多入池 2 条）
        clusters.sort(key=lambda c: c[-1][1], reverse=True)
        for seg in clusters:
            end_ts = seg[-1][1]
            pause_us = now_us - end_ts
            if pause_us < min_pause_us:
                continue
            user_total = sum(len(u) for _, _, u, _, _ in seg)
            if user_total < 12:
                continue

            tail = seg[-2:]
            tail_text = " ".join(f"{u} {a}" for _, _, u, a, _ in tail)
            if _WORK_CMD_NOISE_RE.search(tail_text):
                continue
            last_asst = seg[-1][3].rstrip()
            has_open_question = last_asst.endswith(("？", "?"))
            has_followup_cue = bool(_OPEN_THREAD_CUE_RE.search(tail_text))
            has_multi_turn = len(seg) >= 2 and user_total >= 24

            if not (has_open_question or has_followup_cue or has_multi_turn):
                continue

            # 组装清晰的前情小段（最近 2 轮原貌，存结构化时间与第二人称角色，绝不预烘焙相对时间词）
            anchor_user = next((u for _, _, u, _, _ in reversed(seg) if len(u) >= 8), seg[-1][2] or seg[-1][3])
            recap_lines: list[str] = []
            for _, _, u, a, _ in seg[-2:]:
                if u:
                    recap_lines.append(f"{p_info['user_chat_pronoun']}说：「{u}」")
                if a:
                    recap_lines.append(f"{p_info['self_pronoun']}回：「{a}」")
            recap = "；".join(recap_lines)[:220]
            if has_open_question:
                angle = f"聊到这儿{p_info['self_pronoun']}顺口问了一句，{p_info['user_chat_pronoun']}可能去忙了还没接，自然续问一句"
            elif has_followup_cue:
                angle = "聊到这件事留了后话，顺口问一句进展或怎么样了"
            else:
                angle = "这段话头停下了，顺着这个话头自然接着聊一句"

            card_id = store.enqueue_impulse(
                topic_type="open_thread",
                title=f"没聊完的话头：{_clean_snippet(anchor_user, 38)}",
                grounding=f"open_thread:{seg[-1][0]}",
                context_bundle={
                    "occurred_at_us": end_ts,
                    "source_client": seg[-1][4],
                    "source_channel_label": "聊天端",
                    "speaker_role": "dialogue",
                    "raw_snippet": anchor_user,
                    "summary": recap,
                    "thread_recap": recap,
                    "background": [],
                    "tone_hint": angle,
                    "has_open_question": has_open_question,
                },
                salience=0.86 if (has_open_question or has_followup_cue) else 0.80,
                trigger_hint="any",
                ttl_hours=14.0,
                requires_casual=False,
                opener_mode="callback_riff",
                energy_level="light",
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1
                if added >= 2:
                    break
    except Exception:  # noqa: BLE001
        _LOGGER.debug("curate open_threads failed", exc_info=True)
    return added


def _curate_cross_channel_events(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 ProactiveStore 的跨端 events 表捞取最近 36 小时非本端（如 IDE/桌面）互动，打破单通道失忆。"""
    proactive_db = config.proactive_db_path
    if not proactive_db.is_file():
        return 0

    cutoff_us = dt_to_us(now_utc - dt.timedelta(hours=36))
    added = 0
    try:
        con = sqlite3.connect(f"file:{proactive_db.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT id, client, session_id, occurred_at_us, content
                FROM events
                WHERE event_kind = 'human_turn'
                  AND countable = 1
                  AND LOWER(client) NOT LIKE 'hermes%'
                  AND occurred_at_us >= ?
                ORDER BY occurred_at_us DESC
                LIMIT 20
                """,
                (cutoff_us,),
            ).fetchall()
        finally:
            con.close()

        p_info = resolve_impulse_persona(config)
        assistant_split_re = p_info["assistant_split_re"]

        for r in rows:
            raw_content = str(r["content"] or "").strip()
            if not raw_content or _META_NOISE_RE.search(raw_content):
                continue
            # 提取用户那半段并剥离代码块噪音
            user_part = assistant_split_re.split(raw_content, maxsplit=1)[0]
            user_part = _USER_PREFIX_RE.sub("", user_part).strip()
            user_part = _CODE_FENCE_RE.sub(" [代码片段] ", user_part)
            snippet = _clean_snippet(user_part, 110)
            if len(snippet) < 8 or _WORK_CMD_NOISE_RE.search(snippet):
                continue

            should_casual, reason = should_recall_diary(snippet, config=config)
            if reason in ("system_or_policy", "trivial"):
                continue

            is_work = reason == "focused_work"
            if is_work:
                # 专注工作指令不原样搬到日常闲聊（交由 light_care 轻关心承接）
                continue
            client_name = str(r["client"] or "unknown")
            client_lower = client_name.lower()
            if client_lower.startswith(("agy", "antigravity", "codex", "cursor", "vscode", "opencode")):
                source_channel_label = "桌面端"
            else:
                source_channel_label = "另一端"
            occurred_at_us = int(r["occurred_at_us"] or 0)
            bg = _search_related_background(config, snippet, can_casual=can_casual, limit=1)

            card_id = store.enqueue_impulse(
                topic_type="cross_channel",
                title=f"在{source_channel_label}聊到的：{_clean_snippet(snippet, 42)}",
                grounding=f"event:{client_name}:{r['id']}",
                context_bundle={
                    "occurred_at_us": occurred_at_us,
                    "source_client": client_name,
                    "source_channel_label": source_channel_label,
                    "speaker_role": "user",
                    "raw_snippet": snippet,
                    "summary": snippet,
                    "background": bg,
                    "is_work_context": is_work,
                    "tone_hint": "只在闲下来时顺嘴轻带一句关心，绝不要做成工作汇报或建议清单" if is_work else "顺着这个话题自然聊开",
                },
                salience=0.66 if is_work else 0.74,
                trigger_hint="post_work" if is_work else "any",
                ttl_hours=18.0 if is_work else 36.0,
                requires_casual=False,
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1
                if added >= 2:
                    break
    except Exception:  # noqa: BLE001
        _LOGGER.debug("curate cross_channel failed", exc_info=True)
    return added


def _curate_box_and_daily(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> tuple[int, int]:
    """捞取 BOX 未读收件（物理隔离保险柜）与近 3 天私账日常作为兜底卡片。"""
    box_added = 0
    bp = box_path(config.profile_dir)
    if bp.is_file():
        try:
            safe_text = strip_box_vault_section(bp.read_text(encoding="utf-8", errors="replace"))
            for idx, item in enumerate(unread_items(safe_text, "收件"), start=1):
                body = _clean_snippet(item.text, 120)
                if not body:
                    continue
                card_id = store.enqueue_impulse(
                    topic_type="box_inbox",
                    title=f"收件箱里的东西：{_clean_snippet(body, 40)}",
                    grounding=f"box:{item.date}:{idx}",
                    context_bundle={
                        "summary": f"[BOX收件 {item.date}] {body}",
                        "background": [],
                    },
                    salience=0.80,
                    trigger_hint="any",
                    ttl_hours=48.0,
                    requires_casual=False,
                    now_utc=now_utc,
                )
                if card_id is not None:
                    box_added += 1
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("curate box_inbox failed", exc_info=True)

    daily_added = 0
    if can_casual or not config.memory.diary_gate:
        db_path = config.broker.db_path
        if db_path.is_file():
            cutoff_day = (now_utc.astimezone() - dt.timedelta(days=3)).strftime("%Y-%m-%d")
            try:
                with connect_db(db_path) as conn:
                    rows = conn.execute(
                        """
                        SELECT id, entry_date, content FROM diary_entries
                        WHERE ledger = 'private' AND entry_date >= ?
                        ORDER BY entry_date DESC, id DESC
                        LIMIT 8
                        """,
                        (cutoff_day,),
                    ).fetchall()
                for r in rows:
                    body = _clean_snippet(str(r["content"] or ""), 130)
                    if len(body) < 10 or _META_NOISE_RE.search(body) or _WORK_CMD_NOISE_RE.search(body):
                        continue
                    card_id = store.enqueue_impulse(
                        topic_type="daily_detail",
                        title=_clean_snippet(body, 48),
                        grounding=f"diary:private:{r['entry_date']}:{r['id']}",
                        context_bundle={
                            "summary": f"[{r['entry_date']}] {body}",
                            "background": [],
                        },
                        salience=0.50,  # 仅作兜底，让新鲜事/关心/熟念头优先
                        trigger_hint="idle",
                        ttl_hours=12.0,
                        requires_casual=True,
                        now_utc=now_utc,
                    )
                    if card_id is not None:
                        daily_added += 1
                        if daily_added >= 2:
                            break
            except Exception:  # noqa: BLE001
                _LOGGER.debug("curate daily_detail failed", exc_info=True)
    return box_added, daily_added


def _curate_freeform_slots(
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
    target_pending: int = 2,
) -> int:
    """补充少量无记忆锚点的自由起兴槽位（freeform），打破“每次开口都在翻旧账”。"""
    if not can_casual or target_pending <= 0:
        return 0
    now_us = dt_to_us(now_utc)
    with store._connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM impulse_pool "
            "WHERE topic_type = 'freeform' AND status = 'pending' AND expires_at_us > ?",
            (now_us,),
        ).fetchone()
        existing = int(row["cnt"] or 0) if row is not None else 0
    need = max(0, target_pending - existing)
    if need <= 0:
        return 0

    recent_modes = {m for m, _c in store.recent_dispatched_modes(limit=4)}
    local_day = now_utc.astimezone().date()
    day_seed = local_day.toordinal()
    rotated = list(_FREEFORM_CANDIDATE_MODES[day_seed % len(_FREEFORM_CANDIDATE_MODES):]) + list(
        _FREEFORM_CANDIDATE_MODES[: day_seed % len(_FREEFORM_CANDIDATE_MODES)]
    )
    ordered = [m for m in rotated if m not in recent_modes] + [m for m in rotated if m in recent_modes]

    added = 0
    for mode in ordered:
        meta = OPENER_MODES[mode]
        card_id = store.enqueue_impulse(
            topic_type="freeform",
            title=f"自由起兴：{meta['label']}",
            grounding=f"freeform:{local_day.isoformat()}:{mode}",
            context_bundle={
                "summary": f"无须翻旧记忆，直接用「{meta['label']}」的姿态随口起个自然小话头。",
                "background": [],
                "is_freeform": True,
            },
            salience=0.60,
            trigger_hint="any",
            ttl_hours=24.0,
            requires_casual=True,
            opener_mode=mode,
            energy_level=meta["energy_level"],
            now_utc=now_utc,
        )
        if card_id is not None:
            added += 1
            if added >= need:
                break
    return added


def _curate_light_care(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """策展日常关心（light_care）：优先具体生活惦记，其次按当前时段补一条自然生活关心。"""
    added = 0
    local_now = now_utc.astimezone()
    local_day = local_now.date().isoformat()
    local_hour = local_now.hour

    # 1) 从近期跨端互动或 HOT.md 提取具体惦记（身体/作息/忙完后的状态）
    p_info = resolve_impulse_persona(config)
    assistant_split_re = p_info["assistant_split_re"]
    remembered_snippet = ""
    remembered_grounding = ""
    remembered_occ_us = 0
    remembered_client = ""
    remembered_channel_label = ""
    proactive_db = config.proactive_db_path
    if proactive_db.is_file():
        cutoff_us = dt_to_us(now_utc - dt.timedelta(days=5))
        try:
            con = sqlite3.connect(f"file:{proactive_db.as_posix()}?mode=ro", uri=True, timeout=3)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute(
                    """
                    SELECT id, client, occurred_at_us, content FROM events
                    WHERE event_kind = 'human_turn' AND countable = 1 AND occurred_at_us >= ?
                    ORDER BY occurred_at_us DESC LIMIT 24
                    """,
                    (cutoff_us,),
                ).fetchall()
            finally:
                con.close()
            for r in rows:
                raw = str(r["content"] or "").strip()
                if not raw or _META_NOISE_RE.search(raw):
                    continue
                user_part = assistant_split_re.split(raw, maxsplit=1)[0]
                user_part = _USER_PREFIX_RE.sub("", user_part).strip()
                user_part = _CODE_FENCE_RE.sub(" ", user_part)
                snippet = _clean_snippet(user_part, 90)
                if len(snippet) >= 6 and _CARE_CUE_RE.search(snippet):
                    remembered_snippet = snippet
                    remembered_grounding = f"care:event:{r['id']}"
                    remembered_occ_us = int(r["occurred_at_us"] or 0)
                    remembered_client = str(r["client"] or "")
                    c_low = remembered_client.lower()
                    remembered_channel_label = (
                        "桌面端"
                        if c_low.startswith(("agy", "antigravity", "codex", "cursor", "vscode", "opencode"))
                        else ""
                    )
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("curate light_care events scan failed", exc_info=True)

    if not remembered_snippet:
        hot_path = config.profile_dir / "10_Working" / "HOT.md"
        if hot_path.is_file():
            try:
                for ln in hot_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    clean_ln = _clean_snippet(ln.strip(" \t-*•"), 90)
                    if len(clean_ln) >= 8 and _CARE_CUE_RE.search(clean_ln) and not _META_NOISE_RE.search(clean_ln):
                        remembered_snippet = clean_ln
                        remembered_grounding = f"care:hot:{_norm_dedupe_hash('light_care', clean_ln)}"
                        break
            except OSError:
                pass

    if remembered_snippet:
        care_bundle: dict[str, Any] = {
            "summary": remembered_snippet,
            "background": [],
            "tone_hint": "像熟人顺嘴惦记一句近况或好点没，温暖具体、绝不写成客服关怀或建议清单",
        }
        if remembered_occ_us > 0:
            care_bundle.update({
                "occurred_at_us": remembered_occ_us,
                "source_client": remembered_client,
                "source_channel_label": remembered_channel_label,
                "speaker_role": "user",
                "raw_snippet": remembered_snippet,
            })
        card_id = store.enqueue_impulse(
            topic_type="light_care",
            title=f"惦记着的事：{_clean_snippet(remembered_snippet, 40)}",
            grounding=remembered_grounding,
            context_bundle=care_bundle,
            salience=0.78,
            trigger_hint="any",
            ttl_hours=36.0,
            requires_casual=False,
            opener_mode="warm_care",
            energy_level="light",
            now_utc=now_utc,
        )
        if card_id is not None:
            added += 1

    # 2) 按动态作息画像补一条自然的生活节律关心（严格绑 trigger_hint，避免错时段发问）
    if can_casual:
        rhythm = compute_rhythm_profile(config, now_utc=now_utc)
        cur_slot = str(rhythm.get("current_slot") or "")
        slot_copy: dict[str, tuple[str, str]] = {
            "morning": ("上午状态轻问候", "刚醒不久或上午刚开始，随口问一句睡醒没、今天精神怎么样，轻巧不查岗。"),
            "lunch": ("午饭与歇口气", "差不多到午饭时段了，顺嘴关心一句吃了没或吃啥了，像熟人随口一问。"),
            "afternoon": ("午后犯困轻戳", "下午容易发困走神，轻轻松松问一句这会儿是不是眼皮打架了。"),
            "dinner": ("晚饭与收工状态", "差不多到晚饭时段了，顺嘴关心一句晚饭打算吃啥、今天累不累。"),
            "late_evening": ("睡前收尾轻关心", "临近你平时的睡点了，极轻地问一句是不是快收尾休息了，别熬太晚，不爹味说教。"),
        }
        if cur_slot in slot_copy:
            slot_title, slot_summary = slot_copy[cur_slot]
            card_id = store.enqueue_impulse(
                topic_type="light_care",
                title=f"日常关心：{slot_title}",
                grounding=f"care:{local_day}:{cur_slot}",
                context_bundle={
                    "summary": slot_summary,
                    "background": [],
                    "rhythm_cluster": str(rhythm.get("matched_cluster") or ""),
                    "tone_hint": "熟人之间的自然关心，具体轻巧，严禁“记得多喝水注意休息哦”这种客服腔",
                },
                salience=0.74,
                trigger_hint=cur_slot,
                ttl_hours=4.0,
                requires_casual=True,
                opener_mode="warm_care",
                energy_level="light",
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1

    return added


def curate_impulses(
    config: AppConfig,
    store: ImpulseStore | None = None,
    *,
    now_utc: dt.datetime | None = None,
    can_casual: bool = True,
    ferment: bool = True,
) -> dict[str, Any]:
    """执行一次完整的后台静默策展，聚合活水源并去重入池，随后可选执行轻量后台发酵。"""
    target_store = store or ImpulseStore.from_app_config(config)
    now_dt = ensure_utc(now_utc or target_store.clock.now_utc())

    expired = target_store.expire_stale(now_utc=now_dt)
    open_threads_added = _curate_open_threads(config, target_store, now_utc=now_dt, can_casual=can_casual)
    threads_added = _curate_ongoing_threads(config, target_store, now_utc=now_dt, can_casual=can_casual)
    echoes_added = _curate_memory_echoes(config, target_store, now_utc=now_dt, can_casual=can_casual)
    cross_added = _curate_cross_channel_events(config, target_store, now_utc=now_dt, can_casual=can_casual)
    box_added, daily_added = _curate_box_and_daily(config, target_store, now_utc=now_dt, can_casual=can_casual)
    care_added = _curate_light_care(config, target_store, now_utc=now_dt, can_casual=can_casual)
    freeform_added = _curate_freeform_slots(target_store, now_utc=now_dt, can_casual=can_casual)

    fermented_count = 0
    if ferment and config.memory.impulse.ferment_enabled:
        try:
            from agentbrain.impulse_ferment import ferment_pending_impulses

            fres = ferment_pending_impulses(config, target_store, now_utc=now_dt)
            fermented_count = int(fres.get("fermented", 0))
        except Exception:  # noqa: BLE001 —— 发酵严格 fail-open，绝不阻塞策展
            _LOGGER.debug("impulse fermentation skipped/failed", exc_info=True)

    total_added = open_threads_added + threads_added + echoes_added + cross_added + box_added + daily_added + care_added + freeform_added
    return {
        "ok": True,
        "expired": expired,
        "added_total": total_added,
        "fermented": fermented_count,
        "added_by_type": {
            "open_thread": open_threads_added,
            "ongoing_thread": threads_added,
            "memory_echo": echoes_added,
            "cross_channel": cross_added,
            "box_inbox": box_added,
            "daily_detail": daily_added,
            "light_care": care_added,
            "freeform": freeform_added,
        },
    }


def invalidate_impulses_by_retraction(
    config: AppConfig,
    *,
    note_path: str = "",
    section_key: str = "",
    old_text: str = "",
    now_utc: dt.datetime | None = None,
    store: ImpulseStore | None = None,
) -> int:
    """当某条长期记忆小节或笔记被纠正/覆写时，级联作废关联的待发念头卡。"""
    target_store = store
    if target_store is None:
        db_path = config.broker.state_dir / f"{config.memory.profile}_impulse.db"
        if not db_path.is_file():
            return 0
        target_store = ImpulseStore(db_path)
    return target_store.invalidate_by_retraction(
        note_path=note_path,
        section_key=section_key,
        old_text=old_text,
        now_utc=now_utc,
    )
