"""Phase 1.2 / Phase 2.3 / Phase 3 / Phase 4-Hooks 专项单元测试：
1. 动态相对时间（render_relative_time 05:00 作息日切分）与念头池出口现算（拔除入池预烘焙时间词与「他之前提到」混拼）；
2. impulse / impulse_ferment / proactive_apply / proactive_worker 彻底剥离硬编码人格名并支持 PersonaConfig；
3. 多维反馈极性（corrected 纠错不涨权并小幅阻尼、bad_timing 忙碌仅记时段退避不杀话题兴趣）；
4. 纠错覆写级联失效（invalidate_impulses_by_retraction 二元组包含率 >= 0.45 + cognition.notify_retraction）；
5. 复盘提纯防自我洗脑（fact_kind observed/inferred 溯源防火墙 + occurred_hint 透传）；
6. 夜间分治静默短路（nightly_work 零真人事件 0 LLM 调用 no_change，nightly_diary 空闲日免凑数零重试）；
7. Phase 4 SERA 慢脑钩子（build_crucible_context 注入 + COGNITION_OP_TYPES 投影与真人锚点门控）。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agentbrain import cognition
from agentbrain.config import (
    AppConfig,
    BrokerConfig,
    ImpulseConfig,
    MemoryConfig,
    PersonaConfig,
    ProactiveConfig,
)
from agentbrain.impulse import (
    ImpulseStore,
    classify_feedback_polarity,
    curate_impulses,
    invalidate_impulses_by_retraction,
    render_relative_time,
)
from agentbrain.impulse_ferment import (
    _build_ferment_system_prompt,
    ferment_pending_impulses,
    validate_fermented_payload,
)
from agentbrain.index import reindex
from agentbrain.proactive import (
    EVENT_KIND_HUMAN_TURN,
    EVENT_KIND_REFERENCE_ONLY,
    ClaimedJob,
    ProactiveStore,
)
from agentbrain.proactive_apply import (
    COGNITION_OP_TYPES,
    BatchValidationError,
    sha256_text,
    validate_and_apply_batch,
)
from agentbrain.proactive_clock import ManualClock, dt_to_us
from agentbrain.proactive_worker import (
    _format_event_block,
    _label_event_roles,
    process_claimed_job,
    run_worker_once,
    segment_job_prompts_with_snapshots,
)


def _make_cfg(
    tmp_path: Path,
    *,
    profile: str = "nova",
    persona: PersonaConfig | None = None,
    proactive: ProactiveConfig | None = None,
    impulse: ImpulseConfig | None = None,
) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / profile
    for sub in (
        "10_Working",
        "10_Working/.state",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "20_LongTerm/MOC",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)

    soul = tmp_path / "SOUL.md"
    soul.write_text("# SOUL\n你是敏锐清醒的协作搭档。\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n当前热记忆。\n", encoding="utf-8")

    rt = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18799,
        role="primary",
        index_dir=rt / "index",
        rev_dir=rt / "rev",
        state_dir=rt / "state",
        audit_dir=rt / "audit",
        log_dir=rt / "log",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()

    eff_persona = persona or PersonaConfig(
        enabled=True,
        agent_name="Nova",
        self_pronoun="我",
        user_chat_pronoun="你",
        user_diary_label="用户",
        forbidden_self_pronouns=("她",),
        casual_channel_style="简短松弛的即时通讯口语",
    )
    mem = MemoryConfig(
        profile=profile,
        clients={
            "hermes": {"domain": "personal", "can_casual": True},
            "agy_ide": {"domain": "work"},
        },
        proactive=proactive or ProactiveConfig(enabled=True),
        impulse=impulse or ImpulseConfig(ferment_enabled=True, ferment_max_per_cycle=2, ferment_daily_cap=10),
        persona=eff_persona,
    )
    cfg = AppConfig(
        broker=broker,
        memory=mem,
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )
    reindex(cfg)
    return cfg


def test_zero_hardcoded_specific_persona_in_owned_modules() -> None:
    root = Path(__file__).resolve().parent.parent / "agentbrain"
    targets = (
        root / "impulse.py",
        root / "impulse_ferment.py",
        root / "proactive_apply.py",
        root / "proactive_worker.py",
    )
    banned_token = "li" + "ly"
    for path in targets:
        raw = path.read_text(encoding="utf-8")
        assert banned_token not in raw.lower(), f"{path.name} 仍残留硬编码人格名"


def test_render_relative_time_rhythm_day_boundary() -> None:
    tz = dt.timezone(dt.timedelta(hours=8))
    # 当前本地时间：2026-12-25 14:30+08（作息日 12-25）
    now_local = dt.datetime(2026, 12, 25, 14, 30, tzinfo=tz)
    now_utc = now_local.astimezone(dt.timezone.utc)

    # 1) < 40 分钟 -> 刚才
    t_20m = dt_to_us((now_local - dt.timedelta(minutes=20)).astimezone(dt.timezone.utc))
    assert render_relative_time(t_20m, now_utc, tz=tz) == "刚才"

    # 2) 同作息日上午（09:15）-> 今天上午
    t_morning = dt_to_us(dt.datetime(2026, 12, 25, 9, 15, tzinfo=tz).astimezone(dt.timezone.utc))
    assert render_relative_time(t_morning, now_utc, tz=tz) == "今天上午"

    # 3) 凌晨 02:30（< 05:00 切分线，归属前一个作息日 12-24 的晚间！）-> 昨晚
    t_predawn = dt_to_us(dt.datetime(2026, 12, 25, 2, 30, tzinfo=tz).astimezone(dt.timezone.utc))
    assert render_relative_time(t_predawn, now_utc, tz=tz) == "昨晚"

    # 4) 30 小时前（12-24 08:30）-> 昨天
    t_30h = dt_to_us((now_local - dt.timedelta(hours=30)).astimezone(dt.timezone.utc))
    assert render_relative_time(t_30h, now_utc, tz=tz) == "昨天"

    # 5) 2 个作息日前（12-23 15:00）-> 前天
    t_2d = dt_to_us(dt.datetime(2026, 12, 23, 15, 0, tzinfo=tz).astimezone(dt.timezone.utc))
    assert render_relative_time(t_2d, now_utc, tz=tz) == "前天"

    # 6) 更早（12-18 11:00）-> MM-DD
    t_older = dt_to_us(dt.datetime(2026, 12, 18, 11, 0, tzinfo=tz).astimezone(dt.timezone.utc))
    assert render_relative_time(t_older, now_utc, tz=tz) == "12-18"


def test_dynamic_exit_time_rendering_and_zero_prebaked_time_or_pronoun_mix(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tz = dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    t_event_local = dt.datetime(2026, 12, 24, 9, 0, tzinfo=tz)
    t_curate_local = t_event_local + dt.timedelta(minutes=15)  # 策展入池时距事发仅 15 分钟
    t_pop_local = t_event_local + dt.timedelta(hours=30)       # 30 小时后（次日下午 15:00）才真正取卡/发酵

    t_event_utc = t_event_local.astimezone(dt.timezone.utc)
    t_curate_utc = t_curate_local.astimezone(dt.timezone.utc)
    t_pop_utc = t_pop_local.astimezone(dt.timezone.utc)

    # 写入一条 8 天前旧日记供 memory_echo 入池
    old_diary_date = (t_curate_local.date() - dt.timedelta(days=8)).isoformat()
    (cfg.profile_dir / "30_Diary" / "Private" / f"{old_diary_date}.md").write_text(
        f"# {old_diary_date}\n\n- [21:00:00] (hermes) [wander] 想起雨夜在画廊看到的那幅靛蓝色水彩。\n",
        encoding="utf-8",
    )
    reindex(cfg)

    clock = ManualClock(t_curate_utc)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)
    pstore.ingest_event(
        client="agy_ide",
        session_id="ide-sess-1",
        event_id="ev-cross-1",
        event_kind=EVENT_KIND_HUMAN_TURN,
        occurred_at=t_event_utc,
        content="User: 我刚才在阳台上拍到一朵很像鲸鱼的晚霞云\nAssistant: 画面感太强了",
    )

    istore = ImpulseStore.from_app_config(cfg, clock=clock)
    curate_res = curate_impulses(cfg, istore, now_utc=t_curate_utc, can_casual=True, ferment=False)
    assert curate_res["added_by_type"]["cross_channel"] == 1
    assert curate_res["added_by_type"]["memory_echo"] == 1

    # 核查 SQLite 原始落盘：绝不预烘焙时间标签或「他之前提到：」混拼！
    with sqlite3.connect(str(istore.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT topic_type, title, context_bundle_json FROM impulse_pool").fetchall()
    raw_by_type = {str(r["topic_type"]): (str(r["title"]), json.loads(str(r["context_bundle_json"]))) for r in rows}

    cc_title, cc_bundle = raw_by_type["cross_channel"]
    for forbidden_prebaked in ("刚才在电脑边", "前阵子在另一边", "刚聊过", "他之前提到"):
        assert forbidden_prebaked not in cc_title
        assert forbidden_prebaked not in json.dumps(cc_bundle, ensure_ascii=False)
    assert cc_bundle["occurred_at_us"] == dt_to_us(t_event_utc)
    assert cc_bundle["source_client"] == "agy_ide"
    assert cc_bundle["source_channel_label"] == "桌面端"
    assert cc_bundle["speaker_role"] == "user"
    assert "拍到一朵很像鲸鱼的晚霞云" in cc_bundle["raw_snippet"]

    me_title, me_bundle = raw_by_type["memory_echo"]
    assert "天前" not in me_title
    assert "天前" not in json.dumps(me_bundle, ensure_ascii=False)

    # 在入池时刻（+15 min）预览：动态渲染为「刚才」
    snap_t0 = istore.snapshot(now_utc=t_curate_utc)
    cc_t0 = next(p for p in snap_t0["pending"] if p["topic_type"] == "cross_channel")
    assert cc_t0["summary"].startswith("你刚才在桌面端提过：「我刚才在阳台上拍到一朵很像鲸鱼的晚霞云」")

    # 30 小时后预览与发酵：同一张未改动的卡片动态变成「昨天」，绝不再称「刚才」！
    snap_t30 = istore.snapshot(now_utc=t_pop_utc)
    cc_t30 = next(p for p in snap_t30["pending"] if p["topic_type"] == "cross_channel")
    assert cc_t30["summary"].startswith("你昨天在桌面端提过：「我刚才在阳台上拍到一朵很像鲸鱼的晚霞云」")
    assert "他之前提到" not in cc_t30["summary"]

    seen_prompts: list[str] = []

    def _capture_ferment(_cfg: AppConfig, sys_p: str, usr_p: str) -> dict[str, Any]:
        assert "Nova" in sys_p
        assert "简短松弛的即时通讯口语" in sys_p
        seen_prompts.append(usr_p)
        return {
            "opener_mode": "callback_riff",
            "energy_level": "light",
            "spark": "忽然想起你昨天拍到的那朵鲸鱼晚霞云，不知道今天傍晚还有没有。",
            "hook_angle": "顺嘴问一句今天傍晚的天色",
            "avoid": "别写散文腔",
        }

    fres = ferment_pending_impulses(cfg, istore, now_utc=t_pop_utc, model_caller=_capture_ferment)
    assert fres["fermented"] >= 1
    assert any("你昨天在桌面端提过：" in p for p in seen_prompts)

    # 空 forbidden_self_pronouns 配置下不应拦截「她」
    cfg_allow_she = replace(
        cfg,
        memory=replace(
            cfg.memory,
            persona=PersonaConfig(agent_name="Nova", forbidden_self_pronouns=()),
        ),
    )
    sys_no_forbid = _build_ferment_system_prompt(cfg_allow_she)
    assert "第三人称" not in sys_no_forbid
    assert (
        validate_fermented_payload(
            {"opener_mode": "half_hook", "spark": "刚听完那位女歌手的现场版，她的尾音处理太绝了"},
            fallback_mode="half_hook",
            topic_type="freeform",
            config=cfg_allow_she,
        )
        is not None
    )


def test_multidimensional_feedback_polarity_and_slot_backoff(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    now_utc = dt.datetime(2026, 12, 25, 6, 0, tzinfo=dt.timezone.utc)
    store = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))

    assert classify_feedback_polarity("replied_deep", reply_text="你记错了，不是我说的，那是我朋友") == "corrected"
    assert classify_feedback_polarity("replied_brief", note="我在忙，开会中晚点说") == "bad_timing"
    assert classify_feedback_polarity("replied_deep", reply_text="哈哈确实，后来我还去试了第二种写法") == "engaged_positive"

    # 1) 长篇纠错（outcome=replied_deep 但含纠错词）-> 极性归为 corrected，权重不升反降 (-0.04)，且不孵化线索！
    cid_corr = store.enqueue_impulse(
        topic_type="memory_echo",
        title="旧事：冰美式习惯",
        grounding="g:corr:1",
        context_bundle={"summary": "每天喝冰美式"},
        salience=0.8,
        opener_mode="callback_riff",
        now_utc=now_utc,
    )
    assert cid_corr is not None
    store.pick_next(claim=True, now_utc=now_utc)
    fb_corr = store.record_feedback(
        impulse_id=cid_corr,
        outcome="replied_deep",
        reply_text="不对，你搞错了，我从来不喝冰美式，没有这回事",
        thread_seed={"title": "冰美式品鉴", "summary": "错误线索绝不该入库"},
        now_utc=now_utc,
    )
    assert fb_corr["ok"] is True
    assert fb_corr["polarity"] == "corrected"
    assert fb_corr["new_weight"] == pytest.approx(0.96)
    assert fb_corr["new_opener_weight"] == pytest.approx(0.96)
    assert "seeded_thread" not in fb_corr
    assert store.list_threads() == []

    # 2) 时机不对/在忙 -> 极性归为 bad_timing，话题与模式权重保持 1.0 不受罚，但记录当前时段退避！
    cid_busy = store.enqueue_impulse(
        topic_type="daily_detail",
        title="日常随聊",
        grounding="g:busy:1",
        context_bundle={"summary": "窗外下雪了"},
        salience=0.75,
        opener_mode="micro_moment",
        now_utc=now_utc,
    )
    cid_probe = store.enqueue_impulse(
        topic_type="box_inbox",
        title="探测时段退避分",
        grounding="g:probe:1",
        context_bundle={"summary": "收件箱卡片"},
        salience=0.70,
        opener_mode="half_hook",
        now_utc=now_utc,
    )
    assert cid_busy is not None and cid_probe is not None

    before_backoff = store.pick_next(claim=False, now_utc=now_utc + dt.timedelta(minutes=5))
    assert before_backoff is not None

    fb_busy = store.record_feedback(
        impulse_id=cid_busy,
        outcome="replied_brief",
        reply_text="先别聊，我在忙开会中",
        now_utc=now_utc + dt.timedelta(minutes=5),
    )
    assert fb_busy["polarity"] == "bad_timing"
    assert fb_busy["new_weight"] == pytest.approx(1.0)
    assert fb_busy["new_opener_weight"] == pytest.approx(1.0)
    assert fb_busy.get("slot_backoff_recorded") is True

    # 同一小时槽位再次评估候选分数应受时段退避压制
    after_backoff = store.pick_next(claim=False, min_score=0.01, now_utc=now_utc + dt.timedelta(minutes=10))
    assert after_backoff is not None
    assert after_backoff["score_breakdown"]["period_bonus"] < 1.0


def test_provenance_firewall_inferred_fact_occurred_hint_and_retraction_cascade(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tz = dt.timezone(dt.timedelta(hours=8))
    now_utc = dt.datetime(2026, 12, 25, 4, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(now_utc, tz=tz)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)

    # 先预置大类页 FACT-02-日常.md（含一条旧的错误饮品事实）、一条关联待发念头卡、以及一条关联 hypothesis 透镜
    fact_rel = "20_LongTerm/Facts/FACT-02-日常.md"
    fact_path = cfg.profile_dir / fact_rel
    old_drink_fact = "平时每天早晨固定喝一杯无糖冰美式提神。"
    fact_path.write_text(
        "---\n"
        "type: fact\n"
        "title: 日常\n"
        "summary: 日常习惯总页\n"
        "proactive_owned: true\n"
        "created: '2026-12-10'\n"
        "updated: '2026-12-10'\n"
        "status: active\n"
        "---\n\n"
        "# 日常\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 饮品偏好\n"
        "<!-- section_key: 日常.饮品 -->\n\n"
        f"{old_drink_fact}\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    reindex(cfg)

    # 预置待发念头卡（一张提及无糖冰美式，一张完全无关）
    istore = ImpulseStore.from_app_config(cfg, clock=clock)
    id_stale = istore.enqueue_impulse(
        topic_type="daily_detail",
        title="早上的无糖冰美式",
        grounding="diary:private:2026-12-24:1",
        context_bundle={"summary": "想问问你今天早上喝无糖冰美式提神了没"},
        salience=0.75,
        now_utc=now_utc,
    )
    id_keep = istore.enqueue_impulse(
        topic_type="ongoing_thread",
        title="周末去拍银杏光影",
        grounding="thread:ginkgo",
        context_bundle={"summary": "一直惦记着去老街拍银杏树"},
        salience=0.70,
        now_utc=now_utc,
    )
    assert id_stale is not None and id_keep is not None

    # 预置一条依赖旧饮品事实的 hypothesis 认知透镜
    cognition.apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "lens_upsert",
                "lens_key": "日常.咖啡提神假设",
                "title": "晨间冰美式节律",
                "domain": "daily",
                "body": "惯性陷阱：上午盲目劝休息 → 校准支点：顺着早晨无糖冰美式的提神节奏轻聊",
                "motifs": ["日常节律"],
                "transfer_hooks": ["早上困", "提神"],
                "source_refs": [f"{fact_rel}#日常.饮品"],
            }
        ],
        has_human_source=False,
        now_utc=now_utc,
    )

    # 写入自主开口事件与真实对话事件（将自主开口放在第 5 轮之前，使其落入本批 job 的事件窗口内）
    pstore.ingest_event(
        client="hermes",
        session_id="s-rev",
        event_id="ev-auto-self",
        event_kind=EVENT_KIND_REFERENCE_ONLY,
        content="User: [内部触发]\nAssistant: 早上好呀",
        occurred_at=now_utc,
        meta={"autonomous_opener": True},
    )
    for idx in range(1, 6):
        pstore.ingest_event(
            client="hermes",
            session_id="s-rev",
            event_id=f"ev-{idx}",
            event_kind=EVENT_KIND_HUMAN_TURN,
            content=f"User: 其实我不喝冰美式，一直只喝热岩茶；另外 22 号那天把快门线借给小周了 ({idx})\nAssistant: 记下啦",
            occurred_at=now_utc + dt.timedelta(minutes=idx),
        )

    job = pstore.claim_job("w-p3")
    assert job is not None
    events = pstore.get_job_events(job.job_id)

    # A) 防自我洗脑：observed fact 引用 diary:/state:/wander: 自循环来源必须被拒绝！
    for bad_ref in ("diary:private:2026-12-24:1", "state:状态.念头", "wander:2026-12-24"):
        with pytest.raises(BatchValidationError, match="禁止引用自身日记"):
            validate_and_apply_batch(
                cfg,
                pstore,
                job,
                events,
                {
                    "outcome": "operations",
                    "operations": [
                        {
                            "op_type": "longterm_upsert",
                            "note_type": "fact",
                            "fact_kind": "observed",
                            "title": "自循环伪事实",
                            "content": "从日记推测出的伪事实。",
                            "source_refs": [bad_ref],
                        }
                    ],
                },
                clock=clock,
            )

    # B) 防自我洗脑：observed fact 仅引用自主开口事件也必须被拒绝！
    with pytest.raises(BatchValidationError, match="禁止仅引用自主开口"):
        validate_and_apply_batch(
            cfg,
            pstore,
            job,
            events,
            {
                "outcome": "operations",
                "operations": [
                    {
                        "op_type": "longterm_upsert",
                        "note_type": "fact",
                        "fact_kind": "observed",
                        "title": "自言自语伪事实",
                        "content": "仅靠自己主动开口拼出来的事实。",
                        "source_refs": ["ev-auto-self"],
                    }
                ],
            },
            clock=clock,
        )

    # C) 正常应用：
    #    1) 覆写 日常.饮品（触发念头池与认知透镜级联失效！）
    #    2) 写入一条 fact_kind="inferred" 的待印证印象小节
    #    3) 写入带 occurred_hint="12-22" 的补记旧事日记
    snap = {fact_rel: sha256_text(fact_path.read_text(encoding="utf-8"))}
    summary = validate_and_apply_batch(
        cfg,
        pstore,
        job,
        events,
        {
            "outcome": "operations",
            "operations": [
                {
                    "op_type": "longterm_upsert",
                    "note_type": "fact",
                    "fact_kind": "observed",
                    "title": "饮品偏好",
                    "merge_into": "日常",
                    "section_key": "日常.饮品",
                    "content": "平时不喝冰美式，日常偏爱喝热武夷岩茶。",
                    "source_refs": ["ev-1"],
                },
                {
                    "op_type": "longterm_upsert",
                    "note_type": "fact",
                    "fact_kind": "inferred",
                    "title": "器物审美猜想",
                    "merge_into": "日常",
                    "section_key": "日常.器物印象",
                    "content": "似乎偏爱哑光粗陶胜过亮面瓷器。",
                    "source_refs": ["ev-2"],
                },
                {
                    "op_type": "diary_append",
                    "ledger": "public",
                    "kind": "daily",
                    "event_date": "2026-12-25",
                    "occurred_hint": "12-22",
                    "content": "听用户补聊起 22 号把银色快门线借给了小周。",
                    "source_refs": ["ev-3"],
                },
            ],
        },
        clock=clock,
        snapshot_hashes=snap,
    )
    assert summary.applied_count == 3

    # 验证 FACT-02-日常.md 覆写 + inferred 标记
    updated_fact = fact_path.read_text(encoding="utf-8")
    assert "平时不喝冰美式，日常偏爱喝热武夷岩茶。" in updated_fact
    assert "<!-- fact_kind: inferred -->" in updated_fact
    assert "[印象/待印证] 似乎偏爱哑光粗陶胜过亮面瓷器。" in updated_fact
    # 多小节大类页整页 frontmatter 不应被单个 inferred 小节污染为整页 inferred
    assert "fact_kind: inferred" not in updated_fact.split("---", 2)[1]

    # 验证日记 occurred_hint 落盘为 (事发: 12-22)
    pub_diary = (cfg.profile_dir / "30_Diary" / "Public" / "2026-12-25.md").read_text(encoding="utf-8")
    assert "(事发: 12-22)" in pub_diary
    assert "把银色快门线借给了小周" in pub_diary

    # 验证级联失效 1：关联「无糖冰美式」的待发念头卡已被自动标为 dropped，无关银杏卡完好保留！
    pool_after = istore.snapshot(now_utc=now_utc)
    remaining_ids = [p["id"] for p in pool_after["pending"]]
    assert id_stale not in remaining_ids
    assert id_keep in remaining_ids

    # 验证级联失效 2：COGNITION.md 中的 hypothesis 透镜已被自动标为 needs_recheck！
    doc_after = cognition.load_cognition_document(cfg)
    assert doc_after.lenses["日常.咖啡提神假设"].needs_recheck is True


def test_silent_nightly_work_zero_llm_and_idle_nightly_diary_no_forced_retry(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tz = dt.timezone(dt.timedelta(hours=8))
    clock = ManualClock(dt.datetime(2026, 12, 25, 15, 30, tzinfo=dt.timezone.utc), tz=tz)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)

    # 仅写入一条非真人系统参考通知（countable == False，即当天 0 真人互动）
    pstore.ingest_event(
        client="hermes",
        session_id="sys-sess",
        event_id="sys-1",
        event_kind=EVENT_KIND_REFERENCE_ONLY,
        content="[系统巡检] 索引状态正常",
        occurred_at=dt.datetime(2026, 12, 25, 4, 0, tzinfo=dt.timezone.utc),
        qualifies_nightly=True,
    )

    now_utc = clock.now_utc()
    now_us = dt_to_us(now_utc)
    with pstore._tx() as conn:
        pstore._enqueue_nightly_job(
            conn,
            window_id="2026-12-25",
            revision=1,
            since_event_id=0,
            until_event_id=1,
            event_count=1,
            now_utc=now_utc,
            now_us=now_us,
            job_type="nightly_work",
        )
        pstore._enqueue_nightly_job(
            conn,
            window_id="2026-12-25",
            revision=1,
            since_event_id=0,
            until_event_id=1,
            event_count=1,
            now_utc=now_utc,
            now_us=now_us,
            job_type="nightly_diary",
        )

    llm_calls: list[str] = []

    def _runner(**kwargs: Any) -> dict[str, Any]:
        req = kwargs.get("request") or {}
        llm_calls.append(str(req.get("system_prompt") or ""))
        # 空闲日只返回空操作（0 公账、0 私账），验证绝不触发死磕凑数重试或 NightlyMissingDiaryError！
        return {"ok": True, "content": {"outcome": "operations", "operations": []}}

    # 1) 先跑 nightly_work：零真人事件 -> 0 次模型调用，直接返回 no_change 并成功完结！
    res_work = run_worker_once(cfg, pstore, clock=clock, hermes_runner=_runner)
    assert res_work is not None
    assert res_work.outcome == "no_change"
    assert res_work.segments_processed == 0
    assert len(llm_calls) == 0

    # 2) 再跑 nightly_diary：空闲日仅调用 1 次模型（无重试！），允许 0 条日记安静收尾！
    res_diary = run_worker_once(cfg, pstore, clock=clock, hermes_runner=_runner)
    assert res_diary is not None
    assert res_diary.outcome == "no_change"
    assert len(llm_calls) == 1

    statuses = {j["job_type"]: j["status"] for j in pstore.get_status()["jobs"]}
    assert statuses["nightly_work"] == "succeeded"
    assert statuses["nightly_diary"] == "succeeded"


def test_phase4_crucible_prompt_injection_and_cognition_ops_delegation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    tz = dt.timezone(dt.timedelta(hours=8))
    now_utc = dt.datetime(2026, 12, 25, 10, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(now_utc, tz=tz)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)

    # 先写入一条 open tension，使 cognition.build_crucible_context 非空
    cognition.apply_cognition_operations(
        cfg,
        [
            {
                "op_type": "tension_capture",
                "tension_key": "审美.空旷与悬停",
                "domain": "creative",
                "side_a": "以为偏爱空无一人的冷清站台",
                "side_b": "其实最着迷挤满人的站台发车广播刚响那几秒的悬停感",
                "motifs": ["临界悬停感"],
            }
        ],
        has_human_source=True,
        now_utc=now_utc,
    )

    for i in range(1, 6):
        pstore.ingest_event(
            client="hermes",
            session_id="s-sera",
            event_id=f"sera-{i}",
            event_kind=EVENT_KIND_HUMAN_TURN,
            content=f"User: 聊聊发车前那几秒的悬停感 ({i})\nAssistant: 那种将变未变的张力最抓人",
            occurred_at=now_utc + dt.timedelta(minutes=i),
        )

    job = pstore.claim_job("w-sera")
    assert job is not None
    events = pstore.get_job_events(job.job_id)

    # 验证 worker 角色标签按 PersonaConfig 动态渲染为 [用户/用户] 与 [我/Nova]，且注入 <cognitive_crucible>
    labeled = _label_event_roles("User: 你好\nAssistant: 在呢", config=cfg)
    assert "[用户/用户]: 你好" in labeled
    assert "[我/Nova]: 在呢" in labeled
    ev_blk = _format_event_block(events[0], config=cfg)
    assert "[用户/用户]:" in ev_blk and "[我/Nova]:" in ev_blk

    segments, _ = segment_job_prompts_with_snapshots(cfg, job, events, store=pstore)
    assert len(segments) == 1
    user_payload = segments[0][1]
    assert "<cognitive_crucible>" in user_payload
    assert "审美.空旷与悬停" in user_payload

    # 验证 proactive_apply 支持全部 4 类 COGNITION_OP_TYPES 并精确区分 has_human_source！
    assert COGNITION_OP_TYPES == {"tension_capture", "lens_upsert", "lens_split", "axiom_crystallize"}

    soul_hash_before = sha256_text(cfg.broker.soul_path.read_text(encoding="utf-8"))
    apply_res = validate_and_apply_batch(
        cfg,
        pstore,
        job,
        events,
        {
            "outcome": "operations",
            "operations": [
                {
                    "op_type": "lens_upsert",
                    "lens_key": "审美.临界悬停",
                    "title": "发车前的临界悬停感",
                    "domain": "creative",
                    "body": "惯性陷阱：把收尾写满讲透 → 校准支点：停在动作刚起势尚未落定的半秒",
                    "motifs": ["临界悬停感", "留白与未落定"],
                    "transfer_hooks": ["结尾选哪个", "最后一幕", "戛然而止"],
                    "source_refs": ["sera-1", "sera-2"],
                },
                {
                    "op_type": "lens_upsert",
                    "lens_key": "漫游.无真人锚点猜想",
                    "title": "纯漫游自生猜想",
                    "domain": "creative",
                    "stage": "validated",  # 试图伪造 validated，因无真人 source_ref 必须被锁在 hypothesis！
                    "body": "惯性陷阱：盲目铺陈 → 校准支点：克制留白",
                    "motifs": ["留白与未落定"],
                    "source_refs": ["wander:2026-12-25"],
                },
            ],
        },
        clock=clock,
    )
    assert apply_res.applied_count == 2

    doc = cognition.load_cognition_document(cfg)
    assert doc.lenses["审美.临界悬停"].stage == "validated"
    assert doc.lenses["审美.临界悬停"].human_anchors >= 2
    assert doc.lenses["漫游.无真人锚点猜想"].stage == "hypothesis"
    assert doc.lenses["漫游.无真人锚点猜想"].human_anchors == 0
    assert sha256_text(cfg.broker.soul_path.read_text(encoding="utf-8")) == soul_hash_before
