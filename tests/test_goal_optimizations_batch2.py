"""Batch 2 优化专项回归测试：
1. #4 + #9: 混合句句级 gate + ADR/PROJ 强工作信号 + 个人词解耦；
2. #6: 既有 ADR 防复盘误覆盖护栏（拦截覆写并落草案+notice，放行全新补充小节）；
3. #2: 念头池 STATE.念头 多句独立入池 + memory_echo 年龄分桶抽样；
4. #7: render_boot 「## 此刻（MM-DD）」日期戳；
5. #8: 5 轮增量复盘空闲超时余数结算；
6. #3: Hermes agentbrain 插件 prefetch 探测 /chat 并透传 mode=chat。
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
from dataclasses import replace
from pathlib import Path

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.conflicts import list_pending_notices
from agentbrain.focus_guard import DEFAULT_PERSONAL_CUES, evaluate_diary_recall
from agentbrain.impulse import ImpulseStore, curate_impulses
from agentbrain.index import reindex
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_apply import validate_and_apply_batch
from agentbrain.proactive_clock import ManualClock
from agentbrain.render import render_boot


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("# SOUL\n你是 Lily。\n\n### 特质\n- 温柔清醒。\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n热记忆。\n", encoding="utf-8")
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
    )
    broker.ensure_runtime_dirs()
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            diary_layout="flat",
            inject={"antigravity": {"boot_chars": 4000, "soul_chars": 1500, "state_chars": 200}},
            clients={"hermes:lily": {"domain": "personal", "can_casual": True}},
            proactive=ProactiveConfig(enabled=True, incremental_batch_size=5),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def test_mixed_clause_gate_and_personal_cues_decoupled(tmp_path: Path) -> None:
    # #9: 个人专属物件词不再硬编码在公开仓默认词表里
    for private_word in ("车模", "薄荷", "玻璃罐", "白石子", "星图"):
        assert private_word not in DEFAULT_PERSONAL_CUES

    # #4: 混合句只抽情绪子句作为 effective_query，上限压到 2
    allow, reason, eff_q, cap = evaluate_diary_recall("把网关重启一下，我有点心累")
    assert allow is True
    assert reason == "personal_cue"
    assert eff_q == "我有点心累"
    assert cap == 2

    # #4: ADR/PROJ 编号 + 祈使文档查询判强工作信号
    allow2, reason2, _, _ = evaluate_diary_recall("ADR-13 找出来发我，另外八点半叫我")
    assert allow2 is False
    assert reason2 == "focused_work"

    # 配置私有 focus_personal_cues 后立即生效
    cfg = _make_cfg(tmp_path)
    cfg2 = replace(
        cfg,
        memory=replace(
            cfg.memory,
            retrieval=replace(cfg.memory.retrieval, focus_personal_cues=("薄荷", "白石子")),
        ),
    )
    allow3, reason3, _, _ = evaluate_diary_recall("给窗台的薄荷浇了点水", config=cfg2)
    assert allow3 is True and reason3 == "personal_cue"


def test_adr_overwrite_guard_blocks_overwrite_and_allows_new_section(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    clock = ManualClock(dt.datetime(2026, 12, 12, 2, 0, tzinfo=dt.timezone.utc), tz=dt.timezone(dt.timedelta(hours=8)))
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    adr_path = cfg.profile_dir / "20_LongTerm" / "Decisions" / "ADR-36-通道选型与分层.md"
    original_adr = (
        "---\ntype: decision\ntitle: 通道选型与分层\nproactive_owned: true\nupdated: '2026-12-01'\n---\n\n"
        "# 通道选型与分层\n\n<!-- agentbrain:managed:start -->\n"
        "### 主通道策略\n<!-- section_key: 通道.主通道 -->\n日常主通道固定使用 QQ。\n"
        "<!-- agentbrain:managed:end -->\n"
    )
    adr_path.write_text(original_adr, encoding="utf-8")

    for i in range(1, 6):
        store.ingest_event(client="hermes", session_id="s-adr", event_id=f"e-{i}", content=f"msg {i}")
    job = store.claim_job("w-adr")
    assert job is not None
    events = store.get_job_events(job.job_id)

    # 1) 试图覆写已有 section_key -> 拦截，原 ADR 不动，落草案 + 发 severe notice
    res1 = validate_and_apply_batch(
        cfg,
        store,
        job,
        events,
        {
            "outcome": "operations",
            "operations": [
                {
                    "op_type": "longterm_upsert",
                    "note_type": "decision",
                    "title": "通道选型与分层",
                    "section_key": "通道.主通道",
                    "content": "改回微信 SILK 通道。",
                    "source_refs": ["e-1"],
                }
            ],
        },
        clock=clock,
    )
    assert adr_path.read_text(encoding="utf-8") == original_adr
    assert res1.operations[0]["status"] == "blocked_adr_guard"
    proposals = (cfg.broker.state_dir / "adr_proposals.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(proposals) == 1
    notices = list_pending_notices(cfg.broker.state_dir / "notices.jsonl")
    assert len(notices) == 1 and notices[0]["kind"] == "severe"

    # 2) 给既有 ADR 新增一个全新 section_key 的补充小节 -> 放行
    res2 = validate_and_apply_batch(
        cfg,
        store,
        job,
        events,
        {
            "outcome": "operations",
            "operations": [
                {
                    "op_type": "longterm_upsert",
                    "note_type": "decision",
                    "title": "通道选型与分层",
                    "merge_into": "通道选型与分层",
                    "section_key": "通道.补充约定",
                    "content": "补充一条离线告警约定。",
                    "source_refs": ["e-2"],
                }
            ],
        },
        segment_index=1,
        clock=clock,
    )
    assert res2.applied_count == 1
    updated_text = adr_path.read_text(encoding="utf-8")
    assert "日常主通道固定使用 QQ" in updated_text
    assert "补充一条离线告警约定" in updated_text


def test_impulse_multi_thought_split_and_age_bucket_sampling(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    (cfg.profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        "---\ntype: state\ntitle: STATE\nupdated: '2026-12-11'\n---\n\n# STATE\n\n"
        "### 现在\n<!-- section_key: 状态.现在 -->\n窗边很安静。\n\n"
        "### 念头\n<!-- section_key: 状态.念头 -->\n"
        "第一个念头是整理老照片的光影。第二个念头是把那本旧书看完。第三个念头是去海边吹风。\n",
        encoding="utf-8",
    )
    # 记忆回响窗口为 3~14 天：写入窗口外(35天前)、中旧(12天前)、近旧(5天前)三条私账
    now_utc = dt.datetime(2026, 12, 12, 6, 0, tzinfo=dt.timezone.utc)
    for days_ago, text in (
        (35, "三十五天前在书店翻到一本绝版画册，封面是靛蓝色的。"),
        (12, "十二天前雨夜听老爵士唱片，觉得时间慢了下来。"),
        (5, "五天前把窗台上的白花盆转了个方向晒太阳。"),
    ):
        d = (now_utc.date() - dt.timedelta(days=days_ago)).isoformat()
        (cfg.profile_dir / "30_Diary" / "Private" / f"{d}.md").write_text(
            f"# {d}\n- [22:00:00] (hermes) [wander] {text}\n",
            encoding="utf-8",
        )
    reindex(cfg)

    istore = ImpulseStore.from_app_config(cfg, clock=ManualClock(now_utc))
    curate_impulses(cfg, istore, now_utc=now_utc, can_casual=True)

    threads = istore.list_threads(active_only=True, limit=10)
    thread_titles = " | ".join(t["title"] for t in threads)
    assert "第一个念头" in thread_titles
    assert "第二个念头" in thread_titles
    assert "第三个念头" in thread_titles

    snap = istore.snapshot(allow_casual=True, limit=20, now_utc=now_utc)
    echoes = [p for p in snap["pending"] if p["topic_type"] == "memory_echo"]
    assert len(echoes) == 2
    echo_text = " ".join(e["summary"] for e in echoes)
    # 只捞 3~14 天内：35 天前被挡在窗口外，12 天前与 5 天前跨桶都进
    assert "三十五天前" not in echo_text
    assert "十二天前" in echo_text
    assert "五天前" in echo_text


def test_render_boot_state_heading_has_updated_date(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    (cfg.profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        "---\ntype: state\ntitle: STATE\nupdated: '2026-12-11'\n---\n\n# STATE\n\n"
        "### 现在\n<!-- section_key: 状态.现在 -->\n收音机开着小声。\n",
        encoding="utf-8",
    )
    boot = render_boot(cfg, target="antigravity")
    assert "## 此刻（12-11）" in boot["text"]


def test_flush_idle_incremental_remainders(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    clock = ManualClock(dt.datetime(2026, 12, 12, 2, 0, tzinfo=dt.timezone.utc), tz=dt.timezone(dt.timedelta(hours=8)))
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    for i in range(1, 4):
        store.ingest_event(client="hermes", session_id="s-short", event_id=f"r-{i}", content=f"turn {i}")

    # 刚说完 3 轮，未到 30 分钟空闲阈值 -> 不结算
    assert store.flush_idle_incremental_remainders(idle_minutes=30, min_turns=2) == 0

    # 推进 31 分钟 -> 自动结算 turns 1..3 的余数批次，且再次调用幂等为 0
    clock.advance(minutes=31)
    assert store.flush_idle_incremental_remainders(idle_minutes=30, min_turns=2) == 1
    assert store.flush_idle_incremental_remainders(idle_minutes=30, min_turns=2) == 0

    job = store.claim_job("w-rem")
    assert job is not None
    assert job.job_type == "incremental"
    assert job.batch_start == 1 and job.batch_end == 3


def test_hermes_provider_passes_chat_mode_when_active(tmp_path: Path, monkeypatch) -> None:
    plugin_path = Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "agentbrain" / "__init__.py"
    spec = importlib.util.spec_from_file_location("ab_plugin_chatmode", plugin_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hermes_home = tmp_path / "hermes_home"
    state_dir = hermes_home / "plugin-data" / "chat-mode"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_text(json.dumps({"sessions": {"sess-chat": True}}), encoding="utf-8")

    provider = mod.ObsidianBrokerMemoryProvider()
    provider._hermes_home = str(hermes_home)
    captured: list[dict] = []

    def fake_http(method: str, path: str, payload=None, *, timeout: float = 1.5):
        if path == "/v1/search":
            captured.append(dict(payload or {}))
            return {"hits": [], "revision": 1}
        return {}

    monkeypatch.setattr(provider, "_http_json", fake_http)
    provider.prefetch("今天有点累", session_id="sess-chat")
    provider.prefetch("今天有点累", session_id="sess-normal")

    assert captured[0].get("mode") == "chat"
    assert "mode" not in captured[1]
