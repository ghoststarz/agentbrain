"""P0 止血任务组 A 单元测试：render_delta、file_lock、BOX 读隔离/防归档、写入护栏与 MCP 归并。"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time
from pathlib import Path

import pytest

from agentbrain.acl import AuthIdentity
from agentbrain.archive import plan_archive
from agentbrain.atomic import atomic_write_bytes, file_lock
from agentbrain.box import strip_box_vault_section
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.handoff import read_handoff, upsert_handoff
from agentbrain.index import connect_db, reindex
from agentbrain.parse import parse_note
from agentbrain.proactive_clock import dt_to_us
from agentbrain.render import render_delta
from agentbrain.server import BrokerService, ServiceError

IDENT = AuthIdentity(client_id="codex", domain="work", can_casual=True)

BOX_SAMPLE = """---
type: box
title: BOX
---

# BOX

### 收件

- [ ] 2026-12-01 — 窗台上的玻璃罐

### 发件

- [ ] 2026-12-02 — 今晚风很轻

### 保险柜

- 2026-12-03 — 绝密口令 SECRET-VAULT-9999 [[机密链接]]
"""


def _make_cfg(tmp_path: Path) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    for sub in (
        "10_Working/.state",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "20_LongTerm/MOC",
        "30_Diary/Public",
        "30_Diary/Private",
        "90_Archive",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text("# Lily\nTest soul.\n", encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\nready\n", encoding="utf-8")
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
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            clients={"codex": {"domain": "work", "can_casual": True}},
            proactive=ProactiveConfig(enabled=True, archive_enabled=True, archive_after_days=14),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


# ---------------------------------------------------------------------------
# R-1: render_delta 修复 500 崩溃
# ---------------------------------------------------------------------------


def test_render_delta_does_not_crash_when_revision_advances(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    svc = BrokerService(cfg)
    svc.write_note(
        {"type": "fact", "title": "FACT-01-测试", "content": "一条用于验证 delta 的事实。"},
        identity=IDENT,
    )
    delta = render_delta(cfg, since_rev=0)
    assert delta["changed"] is True
    assert delta["revision"] >= 1
    assert any(n["path"] == "20_LongTerm/Facts/FACT-01-测试.md" for n in delta["recent_notes"])

    via_svc = svc.delta({"since_rev": 0, "target": "codex"})
    assert via_svc["changed"] is True
    assert "FACT-01-测试" in via_svc["summary"]


# ---------------------------------------------------------------------------
# W-2: file_lock 跨进程互斥、超时与 atomic BaseException 清理
# ---------------------------------------------------------------------------


def test_file_lock_mutual_exclusion_and_timeout(tmp_path: Path) -> None:
    lock_file = tmp_path / "locks" / "shared.lock"
    with file_lock(lock_file, timeout=1.0):
        with pytest.raises(TimeoutError):
            with file_lock(lock_file, timeout=0.06, poll_interval=0.01):
                pass

    # 释放后可以立即再次获取
    with file_lock(lock_file, timeout=0.5):
        assert lock_file.exists()


def test_file_lock_waits_for_release(tmp_path: Path) -> None:
    lock_file = tmp_path / "locks" / "wait.lock"
    acquired_second = threading.Event()

    def _holder() -> None:
        with file_lock(lock_file, timeout=1.0):
            time.sleep(0.08)

    t = threading.Thread(target=_holder)
    t.start()
    time.sleep(0.02)
    with file_lock(lock_file, timeout=1.0, poll_interval=0.01):
        acquired_second.set()
    t.join(timeout=2.0)
    assert acquired_second.is_set()


def test_atomic_write_cleans_tmp_on_keyboard_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import agentbrain.atomic as atomic_mod

    target = tmp_path / "note.md"

    def _interrupt_replace(src: Path, dst: Path) -> None:
        raise KeyboardInterrupt("simulated interrupt")

    monkeypatch.setattr(atomic_mod, "_replace_with_retry", _interrupt_replace)
    with pytest.raises(KeyboardInterrupt):
        atomic_write_bytes(target, b"hello")
    assert list(tmp_path.iterdir()) == []


def test_handoff_upsert_uses_state_dir_lock(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    res = upsert_handoff(
        cfg,
        task_key="p0-test",
        status="open",
        summary="验证跨进程锁",
        updated_by="codex",
    )
    assert res["ok"] is True
    assert (cfg.broker.state_dir / "locks" / "lily-handoff.lock").exists()
    data = read_handoff(cfg)
    assert data["tasks"]["p0-test"]["summary"] == "验证跨进程锁"


# ---------------------------------------------------------------------------
# S-1: BOX.md 保险柜读隔离与防 14 天误归档
# ---------------------------------------------------------------------------


def test_strip_box_vault_section_handles_h2_and_h3_and_spaces() -> None:
    stripped = strip_box_vault_section(BOX_SAMPLE)
    assert "窗台上的玻璃罐" in stripped
    assert "今晚风很轻" in stripped
    assert "保险柜" not in stripped
    assert "SECRET-VAULT-9999" not in stripped

    h2_variant = "# BOX\n\n### 收件\n- [ ] 2026-12-01 — 正常\n\n  ##   保险柜  \n- 机密内容\n"
    stripped_h2 = strip_box_vault_section(h2_variant)
    assert "正常" in stripped_h2
    assert "保险柜" not in stripped_h2
    assert "机密内容" not in stripped_h2


def test_read_note_and_get_note_never_leak_box_vault(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    box_file = cfg.profile_dir / "20_LongTerm" / "Entities" / "BOX.md"
    box_file.write_text(BOX_SAMPLE, encoding="utf-8")
    svc = BrokerService(cfg)

    # read_note 整篇读取：可见收发件，绝不泄露保险柜
    r_all = svc.read_note({"note": "20_LongTerm/Entities/BOX.md"}, can_casual=True)
    assert "窗台上的玻璃罐" in r_all["content"]
    assert "今晚风很轻" in r_all["content"]
    assert "SECRET-VAULT-9999" not in r_all["content"]
    assert "保险柜" not in r_all["content"]

    # read_note 指定收件块：正常可读
    r_inbox = svc.read_note({"note": "20_LongTerm/Entities/BOX.md", "block": "收件"}, can_casual=True)
    assert "窗台上的玻璃罐" in r_inbox["content"]
    assert "SECRET-VAULT-9999" not in r_inbox["content"]

    # read_note 明确请求保险柜块：403 拒绝
    with pytest.raises(ServiceError) as exc_info:
        svc.read_note({"note": "20_LongTerm/Entities/BOX.md", "block": "保险柜"}, can_casual=True)
    assert exc_info.value.status_code == 403

    # get_note 按 path 与 title 读取：均不泄露保险柜正文与链接
    g_path = svc.get_note({"path": "20_LongTerm/Entities/BOX.md"})
    assert "窗台上的玻璃罐" in g_path["content"]
    assert "SECRET-VAULT-9999" not in g_path["content"]
    assert all(lnk["title"] != "机密链接" for lnk in g_path["links"])

    g_title = svc.get_note({"title": "BOX"})
    assert "今晚风很轻" in g_title["content"]
    assert "SECRET-VAULT-9999" not in g_title["content"]


def test_archive_never_touches_box_page(tmp_path: Path) -> None:
    now_utc = dt.datetime(2026, 12, 6, 12, 0, tzinfo=dt.timezone.utc)
    now_us = dt_to_us(now_utc)
    old_ts = now_utc.timestamp() - 30 * 86400
    recent_ts = now_utc.timestamp() - 1 * 86400

    cfg = _make_cfg(tmp_path)
    os.utime(cfg.profile_dir / "10_Working" / "HOT.md", (recent_ts, recent_ts))

    entities = cfg.profile_dir / "20_LongTerm" / "Entities"
    box_file = entities / "BOX.md"
    old_other = entities / "ENTITY-旧条目.md"
    box_file.write_text(BOX_SAMPLE, encoding="utf-8")
    old_other.write_text("---\ntype: entity\ntitle: 旧条目\n---\n# 旧条目\n", encoding="utf-8")
    os.utime(box_file, (old_ts, old_ts))
    os.utime(old_other, (old_ts, old_ts))

    candidates = plan_archive(cfg, now_us, days=14)
    rel_paths = [c.rel_path for c in candidates]
    assert "20_LongTerm/Entities/BOX.md" not in rel_paths
    assert "20_LongTerm/Entities/ENTITY-旧条目.md" in rel_paths


# ---------------------------------------------------------------------------
# W-1: 写入路径护栏与 MCP 归并修复
# ---------------------------------------------------------------------------


def test_write_note_rejects_non_whitelist_entity_creation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    svc = BrokerService(cfg)

    with pytest.raises(ServiceError) as exc_info:
        svc.write_note(
            {"type": "entity", "title": "RandomTool", "content": "不应被新建"},
            identity=IDENT,
        )
    assert exc_info.value.status_code == 400
    assert list((cfg.profile_dir / "20_LongTerm" / "Entities").glob("*.md")) == []

    # 白名单内的 STATE.md 允许新建
    res = svc.write_note(
        {"type": "entity", "title": "STATE", "content": "初始状态"},
        identity=IDENT,
    )
    assert res["path"] == "20_LongTerm/Entities/STATE.md"


def test_write_note_adds_title_and_proactive_owned_and_protects_manual_notes(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    svc = BrokerService(cfg)

    # 新建笔记自动补齐 title 与 proactive_owned: true
    res = svc.write_note(
        {"type": "fact", "title": "自由标题", "content": "正文内容"},
        identity=IDENT,
    )
    created = cfg.profile_dir / res["path"]
    fm = parse_note(created, created.read_text(encoding="utf-8")).frontmatter
    assert fm["title"] == "自由标题"
    assert fm["proactive_owned"] is True

    # 手工笔记（无 proactive_owned: true）被 upsert 覆盖时抛 409
    manual = cfg.profile_dir / "20_LongTerm" / "Facts" / "手工笔记.md"
    manual.write_text(
        "---\ntype: fact\ntitle: 手工笔记\ncreated: 2026-12-01\n---\n\n# 手工笔记\n\n手写原文。\n",
        encoding="utf-8",
    )
    with pytest.raises(ServiceError) as exc_info:
        svc.write_note(
            {"type": "fact", "title": "手工笔记", "content": "试图覆盖", "upsert": True},
            identity=IDENT,
        )
    assert exc_info.value.status_code == 409
    assert "手写原文。" in manual.read_text(encoding="utf-8")

    # 显式 force=True 允许覆盖
    res_force = svc.write_note(
        {"type": "fact", "title": "手工笔记", "content": "强制覆盖成功", "upsert": True, "force": True},
        identity=IDENT,
    )
    assert res_force["ok"] is True
    assert "强制覆盖成功" in manual.read_text(encoding="utf-8")


def test_mcp_memory_write_existing_fact_page_merges_and_touches_section(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    facts_dir = cfg.profile_dir / "20_LongTerm" / "Facts"
    work_page = facts_dir / "FACT-01-工作.md"
    work_page.write_text(
        "---\n"
        "type: fact\n"
        "title: 工作\n"
        "proactive_owned: true\n"
        "updated: '2026-12-01'\n"
        "---\n\n"
        "# 工作\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 旧小节\n"
        "<!-- section_key: 工作.旧小节 -->\n\n"
        "旧内容。\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    reindex(cfg)
    svc = BrokerService(cfg)

    # 传入已有大类页文件名 FACT-01-工作：应并入该页，不产生时间戳违规副本，且刷新 last_update_us
    res = svc.write_note_mcp(
        {
            "type": "fact",
            "title": "FACT-01-工作",
            "section_key": "工作.新口径",
            "content": "新口径约定：所有写盘走统一跨进程锁。",
        },
        identity=IDENT,
    )
    assert res["ok"] is True
    assert res["merged"] is True
    assert res["path"] == "20_LongTerm/Facts/FACT-01-工作.md"
    assert [p.name for p in facts_dir.glob("*.md")] == ["FACT-01-工作.md"]

    page_text = work_page.read_text(encoding="utf-8")
    assert "<!-- section_key: 工作.新口径 -->" in page_text
    assert "所有写盘走统一跨进程锁" in page_text

    with connect_db(cfg.broker.db_path) as conn:
        row = conn.execute(
            "SELECT last_ref_us, last_update_us FROM sections WHERE note_path = ? AND section_key = ?",
            ("20_LongTerm/Facts/FACT-01-工作.md", "工作.新口径"),
        ).fetchone()
    assert row is not None
    assert int(row["last_update_us"]) > 0
    assert int(row["last_ref_us"]) > 0

    # 自造不存在的新编号 FACT-04-新大类：不再新开独立页，剥掉前缀并入大类页
    res_fake_no = svc.write_note_mcp(
        {
            "type": "fact",
            "title": "FACT-04-新大类",
            "content": "自造编号正文。",
        },
        identity=IDENT,
    )
    assert res_fake_no["ok"] is True
    assert res_fake_no.get("merged") is True
    assert res_fake_no["path"] == "20_LongTerm/Facts/FACT-01-工作.md"
    assert [p.name for p in facts_dir.glob("*.md")] == ["FACT-01-工作.md"]
    assert "自造编号正文。" in work_page.read_text(encoding="utf-8")

    # 带 fact_key 的写入也不再另开新页，仍并入大类页
    res_fact_key = svc.write_note_mcp(
        {
            "type": "fact",
            "title": "win-fast-exec 底座",
            "fact_key": "tool.win-fast-exec",
            "content": "带 fact_key 的正文。",
        },
        identity=IDENT,
    )
    assert res_fact_key["ok"] is True
    assert res_fact_key.get("merged") is True
    assert res_fact_key["path"] == "20_LongTerm/Facts/FACT-01-工作.md"
    assert [p.name for p in facts_dir.glob("*.md")] == ["FACT-01-工作.md"]

    # 只有显式 create_page=True 才允许新建独立 fact 页
    res_new = svc.write_note_mcp(
        {
            "type": "fact",
            "title": "FACT-04-新大类",
            "content": "独立新大类正文。",
            "create_page": True,
        },
        identity=IDENT,
    )
    assert res_new["ok"] is True
    assert res_new.get("merged") is not True
    assert res_new["path"] == "20_LongTerm/Facts/FACT-04-新大类.md"
    assert (facts_dir / "FACT-04-新大类.md").exists()


def test_mcp_fact_route_prefers_section_key_root_over_merge_into(tmp_path: Path) -> None:
    """merge_into 与 section_key 首段冲突时，以 section_key 首段为准（工具→工作，不进创意页）。"""
    cfg = _make_cfg(tmp_path)
    facts_dir = cfg.profile_dir / "20_LongTerm" / "Facts"
    work_page = facts_dir / "FACT-01-工作.md"
    work_page.write_text(
        "---\ntype: fact\ntitle: 工作\nproactive_owned: true\n---\n\n# 工作\n\n<!-- agentbrain:managed:start -->\n<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    idea_page = facts_dir / "FACT-03-创意.md"
    idea_page.write_text(
        "---\ntype: fact\ntitle: 创意\nproactive_owned: true\n---\n\n# 创意\n\n<!-- agentbrain:managed:start -->\n<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )
    svc = BrokerService(cfg)
    res = svc.write_note_mcp(
        {
            "type": "fact",
            "merge_into": "创意",
            "section_key": "工具.win-fast-exec",
            "title": "win-fast-exec 底座",
            "content": "工具类正文不该落进创意页。",
        },
        identity=IDENT,
    )
    assert res["ok"] is True
    assert res["path"] == "20_LongTerm/Facts/FACT-01-工作.md"
    assert "工具类正文不该落进创意页。" in work_page.read_text(encoding="utf-8")
    assert "工具类正文不该落进创意页。" not in idea_page.read_text(encoding="utf-8")
