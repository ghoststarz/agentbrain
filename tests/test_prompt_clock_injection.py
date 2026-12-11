"""回归测试：复盘 prompt 的时钟注入（header now= + 事件行 sent_at=）。

背景：复盘 prompt 原先没有任何当前时间，事件行只给 UTC，导致白天被写成「夜里」。
本文件锁住三件事：
1. `time_period` 的时段边界；
2. header 里的 `now=` 行确实是本机本地时间；
3. 每条证据行带上本地 `sent_at=`，且与 `occurred_at=`（UTC）并存。
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pytest

from agentbrain.config import (
    AppConfig,
    BrokerConfig,
    MemoryConfig,
    ProactiveConfig,
)
from agentbrain.proactive import ClaimedJob, StoredEvent
from agentbrain.proactive_worker import (
    _format_event_block,
    format_local_now,
    format_local_sent_at,
    segment_job_prompts_with_snapshots,
    time_period,
)


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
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
    soul.write_text("---\nname: lily\n---\n# SOUL\nLily\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n", encoding="utf-8")

    rt = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18798,
        role="primary",
        index_dir=rt / "index",
        rev_dir=rt / "rev",
        state_dir=rt / "state",
        audit_dir=rt / "audit",
        log_dir=rt / "log",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            clients={"hermes": {"domain": "work"}},
            proactive=ProactiveConfig(enabled=True),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def _dummy_job(job_type: str = "incremental", window_id: str | None = None) -> ClaimedJob:
    return ClaimedJob(
        job_id=1,
        job_type=job_type,
        idempotency_key=f"{job_type}:{window_id or 'inc'}:1",
        window_id=window_id,
        revision=1,
        since_event_id=0,
        until_event_id=1,
        event_count=1,
        attempts=1,
        max_attempts=5,
        lease_token="tok-1",
        lease_expires_at_utc="2026-11-29T16:00:00Z",
        client="hermes",
        session_id="s-1",
        batch_start=0,
        batch_end=1,
    )


def _dummy_event(sent_local: dt.datetime | None = None) -> StoredEvent:
    local = sent_local or dt.datetime(2026, 11, 29, 16, 49, 50)
    utc = local.astimezone(dt.timezone.utc)
    return StoredEvent(
        row_id=1,
        client="hermes",
        session_id="s-1",
        event_id="ev-1",
        event_kind="turn",
        occurred_at_utc=utc.isoformat(),
        occurred_at_us=int(local.timestamp() * 1_000_000),
        turn_seq=1,
        content="他说：微信关掉吧，只打字。",
        meta={},
        countable=True,
        qualifies_nightly=True,
        content_truncated=False,
    )


@pytest.mark.parametrize(
    "hour,expected",
    [
        (0, "凌晨"),
        (4, "凌晨"),
        (5, "清晨"),
        (7, "清晨"),
        (8, "上午"),
        (10, "上午"),
        (11, "中午"),
        (12, "中午"),
        (13, "下午"),
        (16, "下午"),
        (17, "傍晚"),
        (18, "傍晚"),
        (19, "晚上"),
        (22, "晚上"),
        (23, "深夜"),
    ],
)
def test_time_period_boundaries(hour: int, expected: str) -> None:
    assert time_period(hour) == expected


def test_time_period_wraps_24h() -> None:
    assert time_period(24) == "凌晨"
    assert time_period(25) == "凌晨"


def test_format_local_now_renders_local_clock() -> None:
    now_utc = dt.datetime(2026, 11, 29, 9, 5, tzinfo=dt.timezone.utc)
    line = format_local_now(now_utc)
    local = now_utc.astimezone()
    assert line.startswith(f"now={local.strftime('%Y-%m-%d %H:%M')}")
    assert f"时段={time_period(local.hour)}" in line
    assert re.search(r"周[一二三四五六日]", line)
    assert "T" not in line and "+00:00" not in line


def test_format_local_now_treats_naive_as_utc() -> None:
    naive = dt.datetime(2026, 11, 29, 9, 5)
    aware = naive.replace(tzinfo=dt.timezone.utc)
    assert format_local_now(naive) == format_local_now(aware)


def test_format_local_sent_at_local_roundtrip() -> None:
    local = dt.datetime(2026, 11, 29, 16, 49, 50)
    us = int(local.timestamp() * 1_000_000)
    assert format_local_sent_at(us) == "11-29 16:49:50"


def test_format_local_sent_at_bad_input_is_empty() -> None:
    assert format_local_sent_at(None) == ""
    assert format_local_sent_at(0) == format_local_sent_at(0)  # 不炸即可
    assert format_local_sent_at(-10**18) == ""


def test_event_block_carries_local_sent_at() -> None:
    block = _format_event_block(_dummy_event())
    assert "sent_at=11-29 16:49:50" in block
    assert "event_id=hermes:s-1:ev-1" in block
    # 紧凑事件头不再重复塞入冗余 UTC occurred_at=
    assert "occurred_at=" not in block


def test_prompt_header_carries_now_line(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    job = _dummy_job()
    event = _dummy_event()
    segments, _ = segment_job_prompts_with_snapshots(cfg, job, [event])
    assert segments, "应当至少产出一段 prompt"
    prompt = segments[0][1]
    head = prompt.splitlines()[:3]
    assert head[0].startswith("job_id=")
    assert any(line.startswith("now=2026-") for line in head), head
    assert "时段=" in head[1]
    assert "sent_at=11-29 16:49:50" in prompt


def test_nightly_prompt_header_carries_now_line(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    job = _dummy_job(job_type="nightly", window_id="2026-11-29")
    segments, _ = segment_job_prompts_with_snapshots(cfg, job, [_dummy_event()])
    prompt = segments[0][1]
    assert re.search(r"^now=2026-\d\d-\d\d \d\d:\d\d 周. 时段=", prompt, re.M)
