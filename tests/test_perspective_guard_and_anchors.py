"""第三层（复盘角色标签 + 第三人称「她」拦截）与第四层（跨端视角锚定）单元测试。"""

from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path

import pytest

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.proactive import ClaimedJob, ProactiveStore, StoredEvent
from agentbrain.proactive_apply import (
    BatchValidationError,
    _find_third_person_self_reference,
    validate_and_apply_batch,
)
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_worker import _format_event_block, _label_event_roles
from agentbrain.render import PERSPECTIVE_ANCHOR, build_perspective_anchor, render_boot
from agentbrain.server import BrokerService


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    (profile_dir / "10_Working").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Entities").mkdir(parents=True, exist_ok=True)
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n测试热记忆。\n", encoding="utf-8")
    soul = tmp_path / "SOUL.md"
    soul.write_text("# SOUL\n你是Lily，存在于Hermes Agent上。\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    return AppConfig(
        broker=BrokerConfig(
            vault_root=vault,
            soul_path=soul,
            port=18765,
            role="primary",
            index_dir=runtime / "index",
            rev_dir=runtime / "rev",
            state_dir=runtime / "state",
            audit_dir=runtime / "audit",
            log_dir=runtime / "logs",
            agy_rules_path=tmp_path / "GEMINI.md",
        ),
        memory=MemoryConfig(
            profile="lily",
            inject={
                "hermes": {"static_chars": 450, "prefetch_chars": 1200},
                "antigravity": {"boot_chars": 4000, "delta_chars": 300, "soul_chars": 1500},
            },
            proactive=ProactiveConfig(enabled=True),
        ),
        broker_config_path=runtime / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def _make_event(event_id: str, content: str) -> StoredEvent:
    return StoredEvent(
        row_id=1,
        client="hermes",
        session_id="s1",
        event_id=event_id,
        event_kind="human_turn",
        countable=True,
        qualifies_nightly=True,
        turn_seq=1,
        occurred_at_utc="2026-12-08T02:00:00+00:00",
        occurred_at_us=1_796_695_200_000_000,
        content=content,
        content_truncated=False,
        meta={},
    )


def test_label_event_roles_rewrites_user_and_assistant_prefixes(tmp_path: Path) -> None:
    raw = "User: 你帮我看看这个问题\nAssistant: 好，我马上查。\n中间一行 User: 不动"
    neutral_labeled = _label_event_roles(raw)
    assert "[我/Assistant]: 好，我马上查。" in neutral_labeled
    assert "中间一行 User: 不动" in neutral_labeled

    cfg = _make_cfg(tmp_path)
    labeled = _label_event_roles(raw, config=cfg)
    assert labeled.startswith("[他/用户]: 你帮我看看这个问题\n[我/Lily]: 好，我马上查。")
    assert "中间一行 User: 不动" in labeled

    block = _format_event_block(_make_event("ev-1", "User: 今天有点累\nAssistant: 辛苦啦"), config=cfg)
    assert "[他/用户]: 今天有点累" in block
    assert "[我/Lily]: 辛苦啦" in block


def test_third_person_self_reference_guard_catches_self_and_allows_third_party() -> None:
    assert _find_third_person_self_reference("自主开口时她可回 NO_REPLY。") is not None
    assert _find_third_person_self_reference("Lily 今天她自己说想休息。") is not None
    assert _find_third_person_self_reference("通过配置控制她开口频率。") is not None
    # 正常提及第三方女性不误杀
    assert _find_third_person_self_reference("他和女同事聊了策划案，她说节奏可以再快点。") is None
    assert _find_third_person_self_reference("我把薄荷挪到窗边，他今天汇报很顺利。") is None


def test_validate_and_apply_batch_rejects_third_person_lily_in_diary_and_state(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    clock = ManualClock(dt.datetime(2026, 12, 8, 2, 0, tzinfo=dt.timezone.utc), tz=dt.timezone(dt.timedelta(hours=8)))
    store = ProactiveStore.from_app_config(cfg, clock=clock)
    ev = _make_event("ev-1", "User: 聊一下自主开口\nAssistant: 好的")
    job = ClaimedJob(
        job_id=1,
        idempotency_key="inc:s1:1",
        job_type="incremental",
        attempts=1,
        max_attempts=3,
        lease_token="tok",
        lease_expires_at_utc="2026-12-08T03:00:00+00:00",
        client="hermes",
        session_id="s1",
        batch_start=1,
        batch_end=1,
        window_id=None,
        revision=None,
        since_event_id=0,
        until_event_id=1,
        event_count=1,
    )

    with pytest.raises(BatchValidationError, match="第三人称"):
        validate_and_apply_batch(
            cfg,
            store,
            job,
            [ev],
            {
                "outcome": "operations",
                "operations": [
                    {
                        "op_type": "diary_append",
                        "ledger": "private",
                        "kind": "daily",
                        "event_date": "2026-12-08",
                        "content": "今晚她自己说有点困，其实只是想歇会儿。",
                        "source_refs": ["ev-1"],
                    }
                ],
            },
            clock=clock,
        )

    with pytest.raises(BatchValidationError, match="第三人称"):
        validate_and_apply_batch(
            cfg,
            store,
            job,
            [ev],
            {
                "outcome": "operations",
                "operations": [
                    {
                        "op_type": "hot_update",
                        "content": "调整自主开口策略，控制她开口的频率。",
                        "source_refs": ["ev-1"],
                    }
                ],
            },
            clock=clock,
        )


def test_render_boot_and_persona_context_include_perspective_anchor(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    assert PERSPECTIVE_ANCHOR.startswith("> 视角锚定：")
    agy_boot = render_boot(cfg, target="antigravity")
    assert build_perspective_anchor(cfg.memory.persona) in agy_boot["text"]

    hermes_boot = render_boot(cfg, target="hermes")
    assert hermes_boot["chars"] <= 450

    svc = BrokerService(cfg)
    ctx = svc.persona_context({"parts": "state"}, can_casual=True)
    assert "perspective_note" in ctx
    assert "「他」" in ctx["perspective_note"] and "「你」" in ctx["perspective_note"]


def test_hermes_plugin_static_protocol_within_450_and_anchored() -> None:
    plugin_path = Path(__file__).resolve().parent.parent / "integrations" / "hermes" / "agentbrain" / "__init__.py"
    spec = importlib.util.spec_from_file_location("ab_plugin_persp", plugin_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert len(mod._STATIC_PROTOCOL_BLOCK) <= 450
    assert "视角锚定" in mod._STATIC_PROTOCOL_BLOCK
