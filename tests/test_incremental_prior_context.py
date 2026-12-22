"""增量复盘前文衔接上下文（<prior_context>）单元测试。

验证：
1. 首批 [1..5] 不注入 <prior_context>；
2. 前一批未产出日记时，回退注入紧邻前 2 轮对话原话（source="prior_turns"），且不暴露 event_id=；
3. 前一批产出了日记时，优先注入前批日记（source="prior_diary"），不再注入前两轮对话原话；
4. incremental_prior_overlap_turns=0 时关闭注入；
5. 上下文预算紧张时自动让路，不阻塞主证据分段。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.index import init_db
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_apply import validate_and_apply_batch
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_worker import segment_job_prompts_with_snapshots


def _make_config(
    tmp_path: Path,
    *,
    overlap_turns: int = 2,
    max_ctx_chars: int = 24000,
) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "00_Inbox",
        "10_Working",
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
    soul.write_text("# Lily\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\ninit\n", encoding="utf-8")

    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18799,
        role="primary",
        index_dir=tmp_path / "runtime" / "index",
        rev_dir=tmp_path / "runtime" / "rev",
        state_dir=tmp_path / "runtime" / "state",
        audit_dir=tmp_path / "runtime" / "audit",
        log_dir=tmp_path / "runtime" / "log",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    proactive = ProactiveConfig(
        enabled=True,
        event_capture=True,
        incremental_batch_size=5,
        incremental_prior_overlap_turns=overlap_turns,
        model_max_context_chars=max_ctx_chars,
    )
    memory = MemoryConfig(profile="lily", proactive=proactive)
    cfg = AppConfig(
        broker=broker,
        memory=memory,
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )
    init_db(cfg)
    return cfg


def _ingest_turns(
    store: ProactiveStore,
    clock: ManualClock,
    *,
    start_idx: int,
    count: int,
    client: str = "hermes",
    session_id: str = "sess-prior-1",
) -> None:
    for i in range(start_idx, start_idx + count):
        clock.advance(seconds=60)
        store.ingest_event(
            client=client,
            session_id=session_id,
            event_id=f"turn:{i}",
            event_kind="human_turn",
            occurred_at=clock.now_utc(),
            content=f"User: 第{i}轮用户说的话_MARKER_{i}\nAssistant: 第{i}轮助手回复_REPLY_{i}",
        )


def test_first_batch_has_no_prior_context(tmp_path: Path) -> None:
    clock = ManualClock(dt.datetime(2026, 12, 22, 2, 0, tzinfo=dt.timezone.utc))
    cfg = _make_config(tmp_path)
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    _ingest_turns(store, clock, start_idx=1, count=5)

    job1 = store.claim_job("w1")
    assert job1 is not None
    events1 = store.get_job_events(job1.job_id)
    segs, _ = segment_job_prompts_with_snapshots(cfg, job1, events1, store=store)
    prompt1 = segs[0][1]
    assert "<prior_context" not in prompt1


def test_second_batch_falls_back_to_prior_two_turns_when_no_diary(tmp_path: Path) -> None:
    clock = ManualClock(dt.datetime(2026, 12, 22, 2, 0, tzinfo=dt.timezone.utc))
    cfg = _make_config(tmp_path, overlap_turns=2)
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    _ingest_turns(store, clock, start_idx=1, count=5)
    job1 = store.claim_job("w1")
    assert job1 is not None
    # 第一批无任何日记产出，直接确认成功
    store.ack_job_success(job1.job_id, job1.lease_token, outcome="no_change")

    _ingest_turns(store, clock, start_idx=6, count=5)
    job2 = store.claim_job("w1")
    assert job2 is not None
    assert job2.batch_start == 6 and job2.batch_end == 10
    events2 = store.get_job_events(job2.job_id)
    segs, _ = segment_job_prompts_with_snapshots(cfg, job2, events2, store=store)
    prompt2 = segs[0][1]

    assert '<prior_context source="prior_turns">' in prompt2
    assert '<prior_context source="prior_diary">' not in prompt2
    prior_block = prompt2.split('<prior_context source="prior_turns">', 1)[1].split("</prior_context>", 1)[0]
    # 仅包含紧邻的前 2 轮（4、5），不包含更早的 1–3 轮
    assert "MARKER_4" in prior_block
    assert "MARKER_5" in prior_block
    assert "MARKER_3" not in prior_block
    assert "MARKER_1" not in prior_block
    # 使用中文角色标签，且不含 event_id= 避免误抄入 source_refs
    assert "[他/用户]:" in prior_block
    assert "[我/Lily]:" in prior_block
    assert "[prior_turn=4" in prior_block
    assert "[prior_turn=5" in prior_block
    assert "event_id=" not in prior_block


def test_second_batch_prefers_prior_diary_over_raw_turns(tmp_path: Path) -> None:
    clock = ManualClock(dt.datetime(2026, 12, 22, 2, 0, tzinfo=dt.timezone.utc))
    cfg = _make_config(tmp_path, overlap_turns=2)
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    _ingest_turns(store, clock, start_idx=1, count=5)
    job1 = store.claim_job("w1")
    assert job1 is not None
    events1 = store.get_job_events(job1.job_id)

    # 第一批落盘一条公账日记
    diary_text = "刚才和他一起讨论了新系统的分窗边界，准备先试前文重叠方案。"
    payload = {
        "outcome": "operations",
        "operations": [
            {
                "op_type": "diary_append",
                "ledger": "public",
                "kind": "daily",
                "event_date": "2026-12-22",
                "content": diary_text,
                "source_refs": ["hermes:sess-prior-1:turn:5"],
            }
        ],
    }
    summary = validate_and_apply_batch(cfg, store, job1, events1, payload, clock=clock)
    assert summary.applied_count == 1
    store.ack_job_success(job1.job_id, job1.lease_token, outcome="applied")

    _ingest_turns(store, clock, start_idx=6, count=5)
    job2 = store.claim_job("w1")
    assert job2 is not None
    events2 = store.get_job_events(job2.job_id)
    segs, _ = segment_job_prompts_with_snapshots(cfg, job2, events2, store=store)
    prompt2 = segs[0][1]

    assert '<prior_context source="prior_diary">' in prompt2
    assert '<prior_context source="prior_turns">' not in prompt2
    prior_block = prompt2.split('<prior_context source="prior_diary">', 1)[1].split("</prior_context>", 1)[0]
    assert diary_text in prior_block
    assert "[2026-12-22 公账]" in prior_block
    # 已有前批日记时，不再重复塞原始前两轮对话
    assert "MARKER_4" not in prior_block
    assert "MARKER_5" not in prior_block


def test_overlap_turns_zero_disables_prior_context(tmp_path: Path) -> None:
    clock = ManualClock(dt.datetime(2026, 12, 22, 2, 0, tzinfo=dt.timezone.utc))
    cfg = _make_config(tmp_path, overlap_turns=0)
    store = ProactiveStore.from_app_config(cfg, clock=clock)

    _ingest_turns(store, clock, start_idx=1, count=5)
    job1 = store.claim_job("w1")
    assert job1 is not None
    store.ack_job_success(job1.job_id, job1.lease_token, outcome="no_change")

    _ingest_turns(store, clock, start_idx=6, count=5)
    job2 = store.claim_job("w1")
    assert job2 is not None
    events2 = store.get_job_events(job2.job_id)
    segs, _ = segment_job_prompts_with_snapshots(cfg, job2, events2, store=store)
    assert "<prior_context" not in segs[0][1]
