"""QQ 通道主语归属、截断修复与当日未完话题（open_thread）回归测试。"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.impulse import ImpulseStore, curate_impulses
from agentbrain.proactive import (
    EVENT_KIND_HUMAN_TURN,
    EVENT_KIND_REFERENCE_ONLY,
    ProactiveStore,
    StoredEvent,
    _normalize_content_for_hash,
)
from agentbrain.proactive_adapters import _clean_hermes_text, _is_autonomous_opener_turn
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_worker import (
    _build_state_slots_block,
    _extract_query_snippet,
    _first_user_turn_is_short,
    _format_event_block,
    _order_events_for_review,
)


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    (profile_dir / "10_Working").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Entities").mkdir(parents=True, exist_ok=True)
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n12-24 测试热记忆。\n", encoding="utf-8")
    soul = tmp_path / "SOUL.md"
    soul.write_text("# SOUL\n你是Lily。\n", encoding="utf-8")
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
            proactive=ProactiveConfig(enabled=True),
        ),
        broker_config_path=runtime / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def _ev(row_id: int, ts_us: int, content: str, *, countable: bool = True, kind: str = "human_turn") -> StoredEvent:
    return StoredEvent(
        row_id=row_id,
        client="hermes",
        session_id="s1",
        event_id=f"hermes:s1:turn:{row_id}",
        event_kind=kind,
        countable=countable,
        qualifies_nightly=True,
        turn_seq=row_id if countable else None,
        occurred_at_utc="2026-12-24T06:05:00+00:00",
        occurred_at_us=ts_us,
        content=content,
        content_truncated=False,
        meta={},
    )


def test_autonomous_opener_purified_and_ordered_chronologically(tmp_path: Path) -> None:
    # 模拟超过 700 字的 [内部触发] 提示词 + 私账摘录，真正回复在最后
    long_prompt = (
        "User: [内部触发 · 非用户消息 · 12-24 周四 14:04]\n"
        + ("你最近几天自己写下的私账摘录：我写了很多字。" * 35)
        + "\nAssistant: 其实挺不喜欢那种开口就“在吗”的消息，像拿手指戳人。"
    )
    silent_prompt = "User: [内部触发 · 非用户消息 · 12-24 周四 14:10]\n说明。\nAssistant: NO_REPLY"

    e_opener = _ev(1, 1000, long_prompt, countable=False, kind=EVENT_KIND_REFERENCE_ONLY)
    e_silent = _ev(2, 1500, silent_prompt, countable=False, kind=EVENT_KIND_REFERENCE_ONLY)
    e_reply = _ev(3, 2000, "User: 那我就不这么喊你了\nAssistant: 倒也不用特意戒。", countable=True)

    ordered = _order_events_for_review([e_reply, e_silent, e_opener])
    assert [e.row_id for e in ordered] == [1, 3]

    block_default = _format_event_block(e_opener, notice_only=True)
    assert "[我/Assistant 主动开口]: 其实挺不喜欢那种开口就“在吗”的消息，像拿手指戳人。" in block_default
    assert "私账摘录" not in block_default
    assert "User:" not in block_default

    cfg = _make_cfg(tmp_path)
    block_lily = _format_event_block(e_opener, notice_only=True, config=cfg)
    assert "[我/Lily 主动开口]: 其实挺不喜欢那种开口就“在吗”的消息，像拿手指戳人。" in block_lily
    assert _format_event_block(e_silent, notice_only=True) == ""
    assert _is_autonomous_opener_turn("[内部触发] hi", "其实挺不喜欢") is True
    assert _is_autonomous_opener_turn("[内部触发] hi", "NO_REPLY") is False


def test_memory_context_stripped_and_image_cross_route_deduped(tmp_path: Path) -> None:
    raw = (
        "What do you see in this image?\n<memory-context>\n"
        "[System note: The following is recalled memory context.]\n</memory-context>"
    )
    cleaned = _clean_hermes_text(raw)
    assert "<memory-context>" not in cleaned
    assert "System note" not in cleaned

    p_content = (
        "User: [1 image] What do you see in this image?\n"
        "[Image attached at: C:/cache/img_1.jpg]\n"
        "<memory-context>\n[System note: recalled]\n"
        "Assistant: 这是远旅手办。"
    )
    s_content = (
        "User: What do you see in this image?\n"
        "[Image attached at: C:/cache/img_1.jpg]\n[screenshot]\n"
        "<memory-context>\n[System note: recalled]\n"
        "Assistant: 这是远旅手办。"
    )
    assert _normalize_content_for_hash(p_content) == _normalize_content_for_hash(s_content)

    # 检索 query 提取不会被 160 字图片路径占满
    q = _extract_query_snippet(p_content, max_chars=160)
    assert "远旅手办" in q
    assert "Image attached" not in q


def test_state_recent_days_keeps_tail_and_short_turn_detection(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    long_days = "10 号：旧事记录。" * 45 + "24 号上午：最新进展在这里。"
    (cfg.profile_dir / "20_LongTerm" / "Entities" / "STATE.md").write_text(
        f"# Lily 的日常\n\n### Lily 的日常\n<!-- section_key: 状态.这几天 -->\n\n{long_days}\n",
        encoding="utf-8",
    )
    block = _build_state_slots_block(cfg)
    assert "24 号上午：最新进展在这里。" in block

    assert _first_user_turn_is_short([_ev(1, 1000, "User: 这俩是一个呢\nAssistant: 哦")]) is True
    assert _first_user_turn_is_short([_ev(1, 1000, "User: 今天我把整个架构从头到尾梳理了一遍发现有三个地方要改\nAssistant: 好")]) is False


def test_curate_open_threads_and_isolate_cross_channel(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    base_now = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(base_now)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)

    # 2 小时前 QQ 上聊到 demo 的 tag 融卡，我反问了一句后他去忙了
    t_chat = base_now - dt.timedelta(hours=2)
    pstore.ingest_event(
        client="hermes",
        session_id="qq-1",
        event_id="hermes:qq-1:turn:1",
        event_kind=EVENT_KIND_HUMAN_TURN,
        content="User: 今天刚做的demo反馈还不错，搞了个按tag融合卡牌政策的东西\nAssistant: 按 tag 融合的话，是两张卡碰上相同 tag 就能合出新政策吗？",
        occurred_at=t_chat,
    )
    # 1 小时前在 Antigravity 桌面端聊了一句生活动态
    pstore.ingest_event(
        client="agy_ide",
        session_id="ide-1",
        event_id="agy_ide:ide-1:turn:1",
        event_kind=EVENT_KIND_HUMAN_TURN,
        content="User: 刚看完一部很有意思的科幻短片，节奏特别好\nAssistant: 听着不错，讲的什么设定？",
        occurred_at=base_now - dt.timedelta(hours=1),
    )

    istore = ImpulseStore.from_app_config(cfg, clock=clock)
    res = curate_impulses(cfg, istore, now_utc=base_now, ferment=False)
    assert res["added_by_type"]["open_thread"] >= 1
    assert res["added_by_type"]["cross_channel"] >= 1

    snap = istore.snapshot(now_utc=base_now)
    by_type = {item["topic_type"]: item for item in snap["pending"]}
    assert "open_thread" in by_type
    assert "tag" in by_type["open_thread"]["summary"].lower()
    assert by_type["open_thread"]["salience"] >= 0.85
    # cross_channel 只采桌面端，不再采 hermes 同端碎句
    assert "cross_channel" in by_type
    assert "科幻短片" in by_type["cross_channel"]["summary"]
