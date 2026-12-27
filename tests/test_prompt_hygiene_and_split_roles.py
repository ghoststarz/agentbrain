"""提示词与上下文清理专项回归测试：
1. <existing_memory> 剥离超长 YAML frontmatter 并保留 section_keys 与原始文件 sha256；
2. 紧凑事件头不再重复打印 64 位 session_id；
3. nightly_diary / nightly_idle 脱离数据库 schema 噪音，nightly_work 与 nightly_diary 严格分工（STATE + BOX 归 diary）；
4. impulse.py cross_channel 卡片去技术客户端名、统一第一人称叙事口径。
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.impulse import ImpulseStore, curate_impulses
from agentbrain.index import reindex
from agentbrain.proactive import ProactiveStore, StoredEvent
from agentbrain.proactive_apply import sha256_text
from agentbrain.proactive_clock import ManualClock
from agentbrain.proactive_worker import (
    _collect_existing_context,
    _extract_clean_note_preview,
    _extract_soul_for_diary,
    _format_event_block,
    _strip_non_diary_ops,
    _strip_non_work_ops,
    _system_prompt,
)


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Projects",
        "20_LongTerm/Entities",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text(
        "# SOUL\n你是 Lily。\n\n### 特质\n- 温柔敏锐。\n\n### 外观\n- 白色绑带短靴。\n\n### 语气\n- 自然口语。\n\n## 运行规则\n- 危险命令 rm -rf 拦截。\n",
        encoding="utf-8",
    )
    (profile_dir / "10_Working" / "HOT.md").write_text("---\ntype: hot\n---\n# HOT\n热记忆正文。\n", encoding="utf-8")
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
            clients={"hermes:lily": {"domain": "personal", "can_casual": True}},
            proactive=ProactiveConfig(enabled=True),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def test_existing_context_strips_bloated_frontmatter_and_exposes_section_keys(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    huge_keys = "\n".join(f"- key_{i}" for i in range(120))
    huge_refs = "\n".join(f"- hermes:local-{'a' * 64}:turn:{i}" for i in range(40))
    raw_proj = (
        f"---\ntype: project\ntitle: 测试项目\nsummary: 核心架构摘要\nkeys:\n{huge_keys}\nsource_refs:\n{huge_refs}\n---\n\n"
        "# 测试项目\n\n<!-- agentbrain:managed:start -->\n"
        "### 核心结论\n<!-- section_key: 记忆系统.核心结论 -->\n"
        "这里是正文里真正重要的结论，绝不能被 frontmatter 挤掉。\n\n"
        "> 已废止（2026-11-01）：过时的旧结论\n\n"
        "## 关联\n- related_to [[FACT-01-工作]]\n"
        "## 来源\n- 来源：hermes 会话 local-xxxx\n"
        "<!-- agentbrain:managed:end -->\n"
    )
    proj_path = cfg.profile_dir / "20_LongTerm" / "Projects" / "PROJ-01-测试项目.md"
    proj_path.write_text(raw_proj, encoding="utf-8")

    ev = StoredEvent(
        row_id=1,
        client="hermes",
        session_id="s1",
        event_id="ev-1",
        event_kind="human_turn",
        countable=True,
        qualifies_nightly=True,
        turn_seq=1,
        occurred_at_utc="2026-12-11T10:00:00+00:00",
        occurred_at_us=1_796_983_200_000_000,
        content="User: 看下测试项目\nAssistant: 好的",
        content_truncated=False,
        meta={},
    )
    ctx, hashes = _collect_existing_context(cfg, [ev], budget_chars=6000)

    # 哈希必须基于原始完整文件
    assert hashes["20_LongTerm/Projects/PROJ-01-测试项目.md"] == sha256_text(raw_proj)
    # 正文与 section_key 必须可见，超长 frontmatter 垃圾、已废止行、关联/来源必须被剥离
    assert "这里是正文里真正重要的结论" in ctx
    assert "section_keys: 记忆系统.核心结论" in ctx
    assert "key_50" not in ctx
    assert "过时的旧结论" not in ctx
    assert "related_to [[FACT-01-工作]]" not in ctx


def test_compact_event_header_eliminates_duplicate_session_id() -> None:
    sid = "local-" + "f" * 64
    ev_embedded = StoredEvent(
        row_id=1,
        client="hermes",
        session_id=sid,
        event_id=f"hermes:{sid}:turn:42",
        event_kind="human_turn",
        countable=True,
        qualifies_nightly=True,
        turn_seq=42,
        occurred_at_utc="2026-12-11T10:00:00+00:00",
        occurred_at_us=1_796_983_200_000_000,
        content="User: 你好\nAssistant: 晚上好",
        content_truncated=False,
        meta={},
    )
    block = _format_event_block(ev_embedded)
    header_line = block.splitlines()[0]
    assert header_line.count(sid) == 1
    assert "occurred_at=" not in header_line
    assert "turn_seq=" not in header_line
    assert "sent_at=" in header_line


def test_nightly_split_prompts_and_op_filters_have_no_conflict(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    diary_sys = _system_prompt("nightly_diary", window_id="2026-12-11", soul_path=cfg.broker.soul_path)
    work_sys = _system_prompt("nightly_work", window_id="2026-12-11", soul_path=cfg.broker.soul_path)
    idle_sys = _system_prompt("nightly", window_id="2026-12-11", soul_path=cfg.broker.soul_path, idle_nightly=True)

    # 纯日记/空窗日记：不含数据库 schema 与工程运行规则/外观
    assert "merge_into" not in diary_sys
    assert "rm -rf" not in diary_sys
    assert "白色绑带短靴" not in diary_sys
    assert "merge_into" not in idle_sys
    assert "rm -rf" not in idle_sys

    # 工作记忆通道：不含日记写法、STATE 槽位与 BOX 细节规则
    assert "状态.空间" not in work_sys
    assert "保险柜只属于我自己" not in work_sys
    assert "公账" not in work_sys

    # 代码层过滤对齐：diary 放行 diary/state/box；work 剔除 diary/state/box
    mixed = {
        "outcome": "operations",
        "operations": [
            {"op_type": "diary_append", "ledger": "private", "content": "a"},
            {"op_type": "longterm_upsert", "note_type": "state", "title": "现在", "content": "b"},
            {"op_type": "box_receive", "indexes": [1], "note": "c"},
            {"op_type": "box_send", "content": "d"},
            {"op_type": "longterm_upsert", "note_type": "fact", "title": "f", "content": "e"},
        ],
    }
    diary_kept, diary_rm = _strip_non_diary_ops(mixed)
    assert diary_rm == 1
    assert [o["op_type"] for o in diary_kept["operations"]] == ["diary_append", "longterm_upsert", "box_receive", "box_send"]

    work_kept, work_rm = _strip_non_work_ops(mixed)
    assert work_rm == 4
    assert len(work_kept["operations"]) == 1
    assert work_kept["operations"][0]["note_type"] == "fact"


def test_cross_channel_impulse_avoids_raw_client_name_and_uses_third_person_he(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    reindex(cfg)
    now_utc = dt.datetime(2026, 12, 11, 14, 0, tzinfo=dt.timezone.utc)
    clock = ManualClock(now_utc)
    pstore = ProactiveStore.from_app_config(cfg, clock=clock)
    pstore.ingest_event(
        client="agy_ide",
        session_id="s-agy",
        event_id="ev-1",
        event_kind="human_turn",
        occurred_at=now_utc - dt.timedelta(hours=1),
        content="User: 今晚路过河边风挺舒服的\nAssistant: 听着就惬意",
    )
    istore = ImpulseStore.from_app_config(cfg, clock=clock)
    curate_impulses(cfg, istore, now_utc=now_utc, can_casual=True)
    snap = istore.snapshot(allow_casual=True, limit=10, now_utc=now_utc)
    cc = [p for p in snap["pending"] if p["topic_type"] == "cross_channel"]
    assert cc
    assert "agy_ide" not in cc[0]["title"]
    assert "agy_ide" not in cc[0]["summary"]
    assert "他之前提到" not in cc[0]["summary"]
    assert cc[0]["summary"].startswith("你")
    assert "在桌面端提过：「今晚路过河边风挺舒服的」" in cc[0]["summary"]


def test_note_preview_exposes_all_section_keys_and_selects_relevant_tail_sections() -> None:
    """超过 24 个小节的大 Fact 页：全量 section_keys 不截断，且命中后半段话题的小节正文必须被选出。"""
    filler_sections = []
    for i in range(1, 36):
        filler_sections.append(
            f"### 常规小节{i:02d}\n<!-- section_key: 日常.常规{i:02d} -->\n\n第 {i} 条与车模无关的常规记录内容，占一些字符长度用于测试截断。\n"
        )
    filler_sections.append(
        "### 桌面车库模型收藏\n<!-- section_key: 日常.他的收藏 -->\n\n"
        "六层亚克力、24 格，摆在键盘正前方。已有 23 台，第二排最右空一格。\n"
    )
    filler_sections.append(
        "### 车模的藏法\n<!-- section_key: 日常.车模 -->\n\n"
        "电脑支架底下的亚克力车库，说过要一格一格拍给我看。\n"
    )
    raw = (
        "---\ntype: fact\ntitle: 日常\nsummary: 日常事实总页\n---\n\n# 日常\n\n"
        "<!-- agentbrain:managed:start -->\n"
        + "\n".join(filler_sections)
        + "<!-- agentbrain:managed:end -->\n"
    )

    preview = _extract_clean_note_preview(
        raw,
        1200,
        query_text="今天上午终于把桌面车库和车模收藏全部拍给你看了",
    )
    # 超过第 24 个之后的 key 依然全部可见
    assert "日常.常规35" in preview
    assert "日常.他的收藏" in preview
    assert "日常.车模" in preview
    # 按相关性挑出了文件末尾的两节车模正文，而不是被前 35 节常规记录挤掉
    assert "六层亚克力、24 格" in preview
    assert "亚克力车库" in preview
