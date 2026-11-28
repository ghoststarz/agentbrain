"""超大系统通知的丢弃与告警去重（provider 侧）。

症状：某个轮询式会话每次 sync_turn 都带着同一条 ~17k 字符的系统通知，
守卫正确地丢弃了它，但每次都记一条 WARNING → 生产日志一天刷 6–26 条同样的行。
判据：同一条通知只告警一次，后续降到 debug，且始终不进 outbox。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

PLUGIN_PATH = (
    Path(__file__).resolve().parent.parent
    / "integrations"
    / "hermes"
    / "agentbrain"
    / "__init__.py"
)


def _load_provider_module() -> Any:
    spec = importlib.util.spec_from_file_location("agentbrain_plugin_notice_guard", PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []
        self.debugs: list[str] = []

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(msg % args if args else str(msg))

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.infos.append(msg % args if args else str(msg))

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.debugs.append(msg % args if args else str(msg))


def _make_provider(mod: Any) -> tuple[Any, _RecordingLogger, list[dict[str, Any]]]:
    provider = mod.ObsidianBrokerMemoryProvider()
    logger = _RecordingLogger()
    provider._logger = logger
    provider._proactive_enabled = True
    provider._proactive_event_capture = True
    provider._proactive_max_payload_chars = 500
    enqueued: list[dict[str, Any]] = []
    provider._enqueue_outbox = lambda ev: enqueued.append(dict(ev))
    return provider, logger, enqueued


def test_oversized_system_notice_warns_once_and_never_enqueues() -> None:
    mod = _load_provider_module()
    provider, logger, enqueued = _make_provider(mod)

    notice = "[IMPORTANT: Background process proc_x completed]\n" + ("细节 " * 400)
    assert len(notice) > 500

    provider.sync_turn(notice, "收到", session_id="sess-req2")
    provider.sync_turn(notice, "收到", session_id="sess-req2")
    provider.sync_turn(notice, "收到", session_id="sess-req2")

    assert enqueued == [], "超大系统通知不应进入 outbox"
    assert len(logger.warnings) == 1, f"同一条通知只该告警一次，实际 {logger.warnings}"
    assert "oversized system_notice" in logger.warnings[0]
    assert logger.debugs, "后续重复应当降到 debug"
    # 同一会话只留一条摘要记录
    assert set(provider._oversized_notice_seen) == {"sess-req2"}


def test_oversized_notice_digest_changes_warn_again_per_session() -> None:
    mod = _load_provider_module()
    provider, logger, enqueued = _make_provider(mod)

    first = "[IMPORTANT: 通知 A]" + ("甲" * 800)
    second = "[IMPORTANT: 通知 B]" + ("乙" * 800)

    provider.sync_turn(first, "收到", session_id="sess-a")
    provider.sync_turn(second, "收到", session_id="sess-a")
    provider.sync_turn(second, "收到", session_id="sess-b")

    assert enqueued == []
    # 内容变了要告警；换会话也是新的一条
    assert len(logger.warnings) == 3


def test_normal_human_turn_still_enqueued() -> None:
    mod = _load_provider_module()
    provider, logger, enqueued = _make_provider(mod)

    provider.sync_turn("那把你说的两个问题再修一下", "好，先看第一个。", session_id="sess-human")

    assert len(enqueued) == 1
    assert enqueued[0]["event_kind"] == "human_turn"
    assert enqueued[0]["session_id"] == "sess-human"
    assert logger.warnings == []
