"""P2 收尾完善项与韧性单元测试（W-6 / P-7a / P-7b / P-7c / O-5 / E-3 / render_boot / L-1）。"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from agentbrain import atomic, diary, index, links, server
from agentbrain.archive import apply_archive, plan_archive
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.handoff import upsert_handoff
from agentbrain.index import check_db_integrity, connect_db, ensure_healthy_index, reindex
from agentbrain.integrations.hermes_review_bridge import _repair_truncated_json
from agentbrain.links import rename_note
from agentbrain.mcp_server import create_mcp_server
from agentbrain.render import render_boot
from agentbrain.section_audit import (
    CANDIDATE_BODY_MAX_CHARS,
    NON_CANDIDATE_PREVIEW_CHARS,
    build_section_audit_prompt,
    discover_audit_candidates,
)
from agentbrain.server import BrokerService


def _make_config(
    tmp_path: Path,
    *,
    diary_layout: str = "flat",
    inject: dict[str, dict[str, Any]] | None = None,
    proactive: ProactiveConfig | None = None,
    soul_text: str = "---\nname: lily\n---\n# SOUL\n你是Lily，信息宇宙的意识体。\n",
) -> AppConfig:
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
        "90_Archive",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    soul = tmp_path / "SOUL.md"
    soul.write_text(soul_text, encoding="utf-8")
    (profile_dir / "10_Working" / "HOT.md").write_text("# HOT\n当前热记忆焦点。\n", encoding="utf-8")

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
            clients={"hermes": {"domain": "work", "can_casual": True}},
            inject=inject or {},
            diary_layout=diary_layout,
            proactive=proactive or ProactiveConfig(enabled=True),
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


# ---------------------------------------------------------------------------
# 1. W-6: rename_note Windows 重试与自动增量索引
# ---------------------------------------------------------------------------


def test_unlink_with_retry_handles_transient_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "locked.md"
    target.write_text("hello", encoding="utf-8")

    real_unlink = os.unlink
    attempts = {"count": 0}

    def flaky_unlink(path: Path | str) -> None:
        attempts["count"] += 1
        if attempts["count"] <= 2:
            raise PermissionError(errno.EACCES, "file in use")
        real_unlink(path)

    monkeypatch.setattr(atomic.os, "unlink", flaky_unlink)
    monkeypatch.setattr(atomic.time, "sleep", lambda _s: None)

    atomic._unlink_with_retry(target)
    assert attempts["count"] == 3
    assert not target.exists()


def test_rename_note_auto_reindexes_and_uses_retry_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    old_note = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-旧名称.md"
    old_note.write_text(
        "---\ntype: fact\ntitle: 旧名称\n---\n\n正文内容。\n",
        encoding="utf-8",
    )
    ref_note = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-02-引用页.md"
    ref_note.write_text(
        "---\ntype: fact\ntitle: 引用页\n---\n\n参见 [[FACT-01-旧名称]]。\n",
        encoding="utf-8",
    )
    reindex(cfg)

    unlink_calls: list[Path] = []
    real_unlink_retry = links._unlink_with_retry

    def spy_unlink(p: Path) -> None:
        unlink_calls.append(p)
        real_unlink_retry(p)

    monkeypatch.setattr(links, "_unlink_with_retry", spy_unlink)

    res = rename_note(cfg, "20_LongTerm/Facts/FACT-01-旧名称.md", "新名称")
    assert res["file_renamed"] is True
    assert res["reindexed"] is True
    assert res["new_path"] == "20_LongTerm/Facts/FACT-01-新名称.md"
    assert unlink_calls == [old_note]

    # 索引库已自动同步为新路径，旧路径已清除
    with connect_db(cfg.broker.db_path) as conn:
        paths = {str(r["path"]) for r in conn.execute("SELECT path FROM notes").fetchall()}
    assert "20_LongTerm/Facts/FACT-01-新名称.md" in paths
    assert "20_LongTerm/Facts/FACT-01-旧名称.md" not in paths

    # auto_reindex=False 与传裸 Path 均保持向后兼容，不触发 reindex
    res_no_idx = rename_note(
        cfg.profile_dir,
        "20_LongTerm/Facts/FACT-01-新名称.md",
        "再改名",
    )
    assert res_no_idx["reindexed"] is False


# ---------------------------------------------------------------------------
# 2. P-7a: section_audit 候选合并小节展示 <=400 字完整正文，非候选 <=60 字摘要
# ---------------------------------------------------------------------------


def test_section_audit_candidate_full_body_vs_non_candidate_summary(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        proactive=ProactiveConfig(enabled=True, section_audit_min_similarity=0.45),
    )
    tail_detail_a = "关键尾巴细节ALPHA_200_CHARS_BEYOND"
    tail_detail_b = "关键尾巴细节BETA_200_CHARS_BEYOND"
    base_prefix = "陨石生成规则与走廊安全距离配置说明：" + ("保持净距与通道顺畅避免卡死玩家走位。" * 8)
    body_a = f"{base_prefix}{tail_detail_a}"
    body_b = f"{base_prefix}{tail_detail_b}"
    assert len(body_a) > 160
    assert len(body_a) <= CANDIDATE_BODY_MAX_CHARS

    other_tail = "不应出现在非候选60字摘要里的长尾巴OMEGA"
    other_body = ("音频混音与声道并发上限参数配置说明，用于控制背景音乐与特效音。" * 3) + other_tail
    assert len(other_body) > NON_CANDIDATE_PREVIEW_CHARS + 20

    proj = cfg.profile_dir / "20_LongTerm" / "Projects" / "PROJ-01-Demo.md"
    proj.write_text(
        "---\ntype: project\ntitle: Demo\n---\n\n# Demo\n\n"
        "<!-- agentbrain:managed:start -->\n"
        f"### 规则版本一\n\n{body_a}\n\n"
        f"### 规则版本二\n\n{body_b}\n\n"
        f"### 无关音频配置\n\n{other_body}\n"
        "<!-- agentbrain:managed:end -->\n",
        encoding="utf-8",
    )

    cands = discover_audit_candidates(cfg)
    assert len(cands) == 1
    cand = cands[0]
    sec_map = {s["heading"]: s for s in cand["sections"]}

    # 候选对小节保留完整正文（上限 400 字），不截断在 120 字导致丢尾巴细节
    assert sec_map["规则版本一"]["in_pairs"] is True
    assert tail_detail_a in sec_map["规则版本一"]["preview"]
    assert sec_map["规则版本二"]["in_pairs"] is True
    assert tail_detail_b in sec_map["规则版本二"]["preview"]

    # 非候选小节裁剪到 60 字以内
    assert sec_map["无关音频配置"]["in_pairs"] is False
    assert len(sec_map["无关音频配置"]["preview"]) <= NON_CANDIDATE_PREVIEW_CHARS
    assert other_tail not in sec_map["无关音频配置"]["preview"]

    prompt = build_section_audit_prompt(cand)
    assert tail_detail_a in prompt
    assert tail_detail_b in prompt
    assert other_tail not in prompt


# ---------------------------------------------------------------------------
# 3. P-7b: _repair_truncated_json 状态机正确处理 [wander]、\" 与代码括号
# ---------------------------------------------------------------------------


def test_repair_truncated_json_state_machine_handles_brackets_and_escapes() -> None:
    # 含 [wander]、转义引号 \"、字符串内代码括号 {foo[0]}，以及末尾截断的第二条操作
    truncated = (
        '{"outcome":"operations","operations":['
        '{"op_type":"append_diary","ledger":"private","content":"[wander] 今天聊到 \\"热修复\\" 和 arr[0] = {x: [1, 2]}"},'
        '{"op_type":"append_diary","ledger":"public","content":"[wander] 半截未闭合'
    )
    repaired = _repair_truncated_json(truncated)
    assert repaired["outcome"] == "operations"
    assert len(repaired["operations"]) == 1
    assert repaired["operations"][0]["content"] == '[wander] 今天聊到 "热修复" 和 arr[0] = {x: [1, 2]}'

    # 嵌套顺序验证：[{ 必须以 }] 逆序闭合（旧 count 算法会拼成 ]}} 导致失败）
    nested_truncated = '{"outcome":"operations","operations":[{"op_type":"noop","note":"a[b]c","count":3,'
    repaired_nested = _repair_truncated_json(nested_truncated)
    assert repaired_nested["operations"][0]["count"] == 3

    # 不可修补文本抛出 ValueError
    with pytest.raises(ValueError):
        _repair_truncated_json("not json at all")


# ---------------------------------------------------------------------------
# 4. P-7c: diary.py 跨天去重精确按日期拼接路径，不再全目录 rglob
# ---------------------------------------------------------------------------


def test_diary_cross_day_dedupe_does_not_rglob(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(
        tmp_path,
        diary_layout="year_month",
        proactive=ProactiveConfig(enabled=True, nightly_recent_diary_days=3),
    )
    # 昨日写在 year_month 布局，前日写在 flat 布局，均应被精确命中
    ym_dir = cfg.profile_dir / "30_Diary" / "Public" / "2026" / "12"
    ym_dir.mkdir(parents=True, exist_ok=True)
    (ym_dir / "2026-12-05.md").write_text(
        "# 2026-12-05 (public)\n\n- [10:00:00] (hermes) 完成 AgentBrain P2 索引自愈与跨天去重改造。\n",
        encoding="utf-8",
    )
    (cfg.profile_dir / "30_Diary" / "Public" / "2026-12-04.md").write_text(
        "# 2026-12-04 (public)\n\n- [11:00:00] (hermes) 梳理了旧版 flat 布局的兼容性方案。\n",
        encoding="utf-8",
    )

    def forbid_iter(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("跨天去重不应调用 iter_diary_files / rglob")

    monkeypatch.setattr(diary, "iter_diary_files", forbid_iter)

    # 命中 year_month 昨日条目
    r1 = diary.append_diary(
        cfg,
        ledger="public",
        content="完成 AgentBrain P2 索引自愈与跨天去重改造。",
        now=dt.datetime(2026, 12, 6, 12, 0, 0),
    )
    assert r1.get("skipped_duplicate") is True
    assert r1.get("skipped_duplicate_scope") == "recent_days"

    # 命中 flat 前日条目
    r2 = diary.append_diary(
        cfg,
        ledger="public",
        content="梳理了旧版 flat 布局的兼容性方案。",
        now=dt.datetime(2026, 12, 6, 12, 5, 0),
    )
    assert r2.get("skipped_duplicate") is True
    assert r2.get("skipped_duplicate_scope") == "recent_days"

    # 全新内容正常写入
    r3 = diary.append_diary(
        cfg,
        ledger="public",
        content="今天下午准备验收全部单元测试并重启服务。",
        now=dt.datetime(2026, 12, 6, 12, 10, 0),
    )
    assert r3.get("skipped_duplicate") is not True
    assert Path(r3["path"]).exists()


# ---------------------------------------------------------------------------
# 5. O-5: 数据库启动自愈 (quick_check) + /healthz & /v1/status 暴露 soul_drift
# ---------------------------------------------------------------------------


def test_db_integrity_and_ensure_healthy_index_rebuilds_corrupt_db(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    note = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-恢复测试.md"
    note.write_text("---\ntype: fact\ntitle: 恢复测试\n---\n\n自愈重建验证内容。\n", encoding="utf-8")

    # 缺失 DB 返回 False
    assert check_db_integrity(cfg.broker.db_path) is False

    # 正常 DB 返回 True
    reindex(cfg)
    assert check_db_integrity(cfg.broker.db_path) is True
    ok_res = ensure_healthy_index(cfg)
    assert ok_res["healthy"] is True
    assert ok_res["rebuilt"] is False

    # 破坏 DB 文件 + 伪造损坏 WAL
    cfg.broker.db_path.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE" * 100)
    wal_path = cfg.broker.db_path.with_name(f"{cfg.broker.db_path.name}-wal")
    wal_path.write_bytes(b"corrupt wal bytes")
    assert check_db_integrity(cfg.broker.db_path) is False

    # BrokerService 启动自动触发自愈重建
    svc = BrokerService(cfg)
    assert check_db_integrity(cfg.broker.db_path) is True
    backups = list(cfg.broker.index_dir.glob("agentbrain.db.corrupt.*"))
    assert len(backups) == 1
    assert not wal_path.exists()

    # 重建后数据完整
    st = svc.status()
    assert st["notes"] >= 1


def test_healthz_and_status_expose_cached_soul_drift(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    reindex(cfg)
    assert cfg.broker.soul_path is not None

    soul_hash = hashlib.sha256(cfg.broker.soul_path.read_bytes()).hexdigest()
    baseline_path = cfg.broker.state_dir / "soul_baseline.json"
    baseline_path.write_text(
        json.dumps({"soul_path": str(cfg.broker.soul_path), "sha256": soul_hash}),
        encoding="utf-8",
    )

    svc = BrokerService(cfg)
    assert svc.healthz()["soul_drift"] is False
    assert svc.status()["soul_drift"] is False
    first_cache = svc._soul_drift_cache
    assert first_cache is not None and first_cache[4] is False

    # 修改 SOUL.md 后应立刻感知漂移
    cfg.broker.soul_path.write_text("# SOUL\n内容已经发生漂移变更！\n", encoding="utf-8")
    assert svc.healthz()["soul_drift"] is True
    assert svc.status()["soul_drift"] is True


# ---------------------------------------------------------------------------
# 6. E-3: _resolve_note_by_title 索引优先 + /v1/search 与 MCP 透传过滤参数
# ---------------------------------------------------------------------------


def test_resolve_note_by_title_no_disk_scan_when_db_exists_and_lightweight_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    indexed_note = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-已索引.md"
    indexed_note.write_text("---\ntype: fact\ntitle: 已索引\n---\n\n内容。\n", encoding="utf-8")
    reindex(cfg)

    # DB 存在时，磁盘上未入库的新文件不应触发磁盘全盘扫描
    unindexed_note = cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-02-未入库.md"
    unindexed_note.write_text(
        "---\ntype: fact\ntitle: 未入库标题\naliases:\n  - 秘密别名\n---\n\n内容。\n",
        encoding="utf-8",
    )
    svc = BrokerService(cfg)
    assert svc._resolve_note_by_title("未入库标题") is None

    # 删除 DB 后才允许磁盘回退，且仅用 split_frontmatter（绝不调用 parse_note）
    cfg.broker.db_path.unlink()

    def forbid_parse_note(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("磁盘回退不应执行完整 parse_note")

    monkeypatch.setattr(server, "parse_note", forbid_parse_note)
    assert svc._resolve_note_by_title("未入库标题") == "20_LongTerm/Facts/FACT-02-未入库.md"
    assert svc._resolve_note_by_title("秘密别名") == "20_LongTerm/Facts/FACT-02-未入库.md"


def test_search_forwards_filter_params_and_mcp_memory_search(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    (cfg.profile_dir / "20_LongTerm" / "Facts" / "FACT-01-网络.md").write_text(
        "---\ntype: fact\ntitle: 网络配置\n---\n\n量子信道协议与延迟优化方案。\n",
        encoding="utf-8",
    )
    (cfg.profile_dir / "20_LongTerm" / "Decisions" / "ADR-01-网络.md").write_text(
        "---\ntype: decision\ntitle: 网络架构决策\n---\n\n量子信道协议与延迟优化方案决策。\n",
        encoding="utf-8",
    )
    reindex(cfg)

    svc = BrokerService(cfg)
    res_decision = svc.search(
        {
            "query": "量子信道协议",
            "note_types": ["decision"],
            "include_connected": False,
            "include_excerpt": False,
        }
    )
    assert res_decision["hits"]
    assert all(h["type"] == "decision" for h in res_decision["hits"])
    assert all(h["connected"] == [] for h in res_decision["hits"])
    assert all(h["excerpt"] == "" for h in res_decision["hits"])

    res_prefix = svc.search(
        {
            "query": "量子信道协议",
            "types": "fact",
            "path_prefix": "20_LongTerm/Facts/",
        }
    )
    assert res_prefix["hits"]
    assert all(h["path"].startswith("20_LongTerm/Facts/") for h in res_prefix["hits"])

    # MCP memory_search 工具同样注册了 note_types / path_prefix 可选参数
    mcp = create_mcp_server(cfg, client_id="hermes")
    tool_mgr = getattr(mcp, "_tool_manager", None)
    if tool_mgr is not None and hasattr(tool_mgr, "get_tool"):
        tool = tool_mgr.get_tool("memory_search")
        assert tool is not None
        raw = tool.fn(query="量子信道协议", note_types=["decision"], path_prefix="20_LongTerm/Decisions/")
    else:
        import asyncio

        res_blocks = asyncio.run(
            mcp.call_tool(
                "memory_search",
                {
                    "query": "量子信道协议",
                    "note_types": ["decision"],
                    "path_prefix": "20_LongTerm/Decisions/",
                },
            )
        )
        blocks = res_blocks[0] if isinstance(res_blocks, tuple) else res_blocks
        raw = blocks[0].text
    parsed = json.loads(raw)
    assert parsed["hits"]
    assert all(h["type"] == "decision" for h in parsed["hits"])


# ---------------------------------------------------------------------------
# 7. render_boot 紧凑预算不产出 16 字残片与空壳标题
# ---------------------------------------------------------------------------


def test_render_boot_compact_budget_avoids_tiny_handoff_fragment(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        inject={"codex": {"boot_chars": 220, "soul_chars": 120}},
    )
    (cfg.profile_dir / "10_Working" / "HOT.md").write_text(
        "# HOT\n" + ("重要热记忆进展内容不可丢失。" * 10) + "\n",
        encoding="utf-8",
    )
    upsert_handoff(
        cfg,
        task_key="p2-cleanup-task",
        status="open",
        summary="这是一段很长的接力任务摘要，在紧凑预算下如果硬砍成 16 字会变成毫无意义的残片。",
    )
    upsert_handoff(
        cfg,
        task_key="p2-second-task",
        status="open",
        summary="第二条未关闭接力任务摘要，同样很长用于触发紧凑预算裁剪逻辑。",
    )

    out = render_boot(cfg, target="codex")
    text = out["text"]
    assert out["truncated"] is True
    assert out["chars"] <= 220
    # 不再输出空壳 `## 待续` 与 16 字残片
    assert "## 待续\n" not in text
    assert "- [open] p2-clea" not in text
    # 要么是极简一行 `待续: 2 项`，要么在极端预算下整块省略，优先保住 HOT
    assert ("待续: 2 项" in text) or ("待续" not in text)
    assert "重要热记忆进展内容" in text


# ---------------------------------------------------------------------------
# 8. L-1: plan_archive 归档超过 30 天的已废止 ADR 到 90_Archive/Decisions/
# ---------------------------------------------------------------------------


def test_plan_archive_supersedes_old_adr_to_decisions_archive(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        proactive=ProactiveConfig(enabled=True, archive_enabled=True, archive_after_days=14),
    )
    now_dt = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=dt.timezone.utc)
    now_us = int(now_dt.timestamp() * 1_000_000)

    old_superseded = cfg.profile_dir / "20_LongTerm" / "Decisions" / "ADR-01-旧决策.md"
    old_superseded.write_text(
        "---\ntype: decision\ntitle: 旧决策\nsuperseded_by: ADR-02-新决策\n---\n\n已废止旧方案。\n",
        encoding="utf-8",
    )
    recent_superseded = cfg.profile_dir / "20_LongTerm" / "Decisions" / "ADR-02-近期废止.md"
    recent_superseded.write_text(
        "---\ntype: decision\ntitle: 近期废止\nsuperseded_by: ADR-03-最新决策\n---\n\n刚废止 10 天。\n",
        encoding="utf-8",
    )
    active_adr = cfg.profile_dir / "20_LongTerm" / "Decisions" / "ADR-03-最新决策.md"
    active_adr.write_text(
        "---\ntype: decision\ntitle: 最新决策\n---\n\n现行有效决策。\n",
        encoding="utf-8",
    )

    # 设置 mtime：old_superseded=45天前，recent_superseded=10天前，active_adr=5天前
    ts_45d = (now_dt - dt.timedelta(days=45)).timestamp()
    ts_10d = (now_dt - dt.timedelta(days=10)).timestamp()
    ts_5d = (now_dt - dt.timedelta(days=5)).timestamp()
    os.utime(old_superseded, (ts_45d, ts_45d))
    os.utime(recent_superseded, (ts_10d, ts_10d))
    os.utime(active_adr, (ts_5d, ts_5d))

    # 即使 old_superseded 刚被检索访问过（last_access_us 为 1 天前），因已废止超 30 天仍应归档
    reindex(cfg)
    ts_1d_us = int((now_dt - dt.timedelta(days=1)).timestamp() * 1_000_000)
    with connect_db(cfg.broker.db_path, immediate=True) as conn:
        conn.execute(
            "UPDATE notes SET last_access_us = ? WHERE path = ?",
            (ts_1d_us, "20_LongTerm/Decisions/ADR-01-旧决策.md"),
        )
        conn.commit()

    plan = plan_archive(cfg, now_us, days=14, superseded_archive_days=30)
    rel_map = {c.rel_path: c for c in plan}
    assert "20_LongTerm/Decisions/ADR-01-旧决策.md" in rel_map
    assert rel_map["20_LongTerm/Decisions/ADR-01-旧决策.md"].dest_rel_path == "90_Archive/Decisions/ADR-01-旧决策.md"
    assert rel_map["20_LongTerm/Decisions/ADR-01-旧决策.md"].reason == "superseded_adr"
    assert "20_LongTerm/Decisions/ADR-02-近期废止.md" not in rel_map
    assert "20_LongTerm/Decisions/ADR-03-最新决策.md" not in rel_map

    records = apply_archive(cfg, plan, now_utc=now_dt)
    assert len(records) == 1
    assert records[0].archived_path == "90_Archive/Decisions/ADR-01-旧决策.md"
    assert (cfg.profile_dir / "90_Archive" / "Decisions" / "ADR-01-旧决策.md").exists()
    assert not old_superseded.exists()
