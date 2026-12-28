"""Phase 1 记忆精度止血与跨层接缝单元测试：
- 小节级检索聚合（同页最多 2 节）、section_excerpt (<=140字) 与小节级冷却
- 日记 occurred_hint 双向解析、迁移与 [RECALLED_MOMENTS] 双时间渲染
- Focus Guard 单字误判修复、回忆词中性化、chat 模式强工程切回与域隔离
- 40_Media 工作态过滤、会话 work_focus_stack 穿插恢复与 invalidate_search_cooldowns
- time_gap 真人互动时间与后台活动时间分离
- 去硬编码人格校验与 Phase 4 SERA cognitive overlay 前台接缝校验
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import re
import sqlite3
import sys
import types
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from agentbrain.acl import AuthIdentity
from agentbrain.config import AppConfig
from agentbrain.diary import append_diary, parse_diary_entry_line, parse_diary_file_entries
from agentbrain.focus_guard import evaluate_diary_recall, resolve_domain_filter, should_recall_diary
from agentbrain.index import (
    _ensure_diary_tables,
    _ensure_notes_columns,
    connect_db,
    derive_note_domain,
    reindex,
    reindex_diary_only,
    reindex_media_only,
)
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_clock import ManualClock
from agentbrain.retrieve import search_diary, search_notes
from agentbrain.server import BrokerService

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PLUGIN_PATH = _REPO_ROOT / "integrations" / "hermes" / "agentbrain" / "__init__.py"


def _load_hermes_plugin() -> Any:
    spec = importlib.util.spec_from_file_location("agentbrain_phase1_hermes_plugin", _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_note(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. index.py & diary.py: domain / fact_kind / occurred_hint 解析与迁移
# ---------------------------------------------------------------------------


def test_notes_domain_and_fact_kind_derivation_and_migration(isolated_env: AppConfig) -> None:
    assert derive_note_domain("20_LongTerm/Entities/STATE.md", "STATE", {}) == "daily"
    assert derive_note_domain("20_LongTerm/Facts/FACT-02-日常.md", "FACT-02-日常", {}) == "daily"
    assert derive_note_domain("20_LongTerm/Facts/FACT-03-创意.md", "FACT-03-创意", {}) == "creative"
    assert derive_note_domain("20_LongTerm/Facts/FACT-01-工作.md", "FACT-01-工作", {}) == "work"
    assert derive_note_domain("20_LongTerm/Decisions/ADR-12.md", "ADR-12", {"type": "decision"}) == "work"
    assert derive_note_domain("20_LongTerm/Projects/PROJ-01.md", "PROJ-01", {"type": "project"}) == "work"
    assert derive_note_domain("20_LongTerm/Facts/自定义.md", "自定义", {"domain": "creative"}) == "creative"
    assert derive_note_domain("20_LongTerm/Entities/COGNITION.md", "COGNITION", {}) == "shared"

    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Entities/STATE.md",
        "---\ntype: entity\ntitle: STATE\n---\n# STATE\n### 现在\n窗外下着小雨。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/FACT-02-日常.md",
        "---\ntype: fact\ntitle: FACT-02-日常\n---\n# FACT-02-日常\n### 饮品\n平时喜欢热乌龙茶。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/推测笔记.md",
        "---\ntype: fact\nfact_kind: inferred\n---\n# 推测笔记\n偏好深夜写代码。\n",
    )
    reindex(isolated_env)

    with connect_db(isolated_env.broker.db_path) as conn:
        rows = {
            str(r["title"]): (str(r["domain"]), str(r["fact_kind"]))
            for r in conn.execute("SELECT title, domain, fact_kind FROM notes").fetchall()
        }
    assert rows["STATE"] == ("daily", "observed")
    assert rows["FACT-02-日常"] == ("daily", "observed")
    assert rows["推测笔记"] == ("", "inferred")


def test_legacy_sqlite_migration_adds_domain_fact_kind_and_occurred_hint(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            type TEXT,
            fm_json TEXT NOT NULL,
            mtime REAL NOT NULL,
            hash TEXT NOT NULL
        );
        INSERT INTO notes (path, title, type, fm_json, mtime, hash)
        VALUES ('20_LongTerm/Facts/FACT-02-日常.md', 'FACT-02-日常', 'fact', '{"fact_kind": "inferred"}', 1.0, 'h1');
        CREATE TABLE diary_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT NOT NULL,
            ledger TEXT NOT NULL,
            entry_date TEXT NOT NULL,
            time_hm TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'daily',
            content TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            mtime REAL NOT NULL
        );
        """
    )
    _ensure_notes_columns(conn)
    _ensure_diary_tables(conn)
    conn.commit()

    nrow = conn.execute("SELECT domain, fact_kind FROM notes WHERE id = 1").fetchone()
    assert nrow["domain"] == "daily"
    assert nrow["fact_kind"] == "inferred"
    dcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(diary_entries)").fetchall()}
    assert "occurred_hint" in dcols
    conn.close()


def test_diary_occurred_hint_roundtrip_and_backward_compatibility(isolated_env: AppConfig) -> None:
    # 1) append_diary 写入带 occurred_hint 的条目
    rec_dt = dt.datetime(2026, 12, 25, 10, 30, 0)
    res = append_diary(
        isolated_env,
        ledger="public",
        content="他提到把银色快门线借给了小陈，小陈答应明天归还。",
        author="hermes",
        occurred_hint="12-22",
        now=rec_dt,
    )
    assert res["ok"] is True
    assert res["occurred_hint"] == "12-22"

    diary_file = Path(res["path"])
    raw_disk = diary_file.read_text(encoding="utf-8")
    assert "- [10:30:00] (事发: 12-22) (hermes) 他提到把银色快门线借给了小陈" in raw_disk

    # 2) 同时混入旧格式（无署名括号开头、HH:MM 短时间戳、wander）验证 100% 向后兼容
    extra_lines = (
        "- [11:15] (事发: 2026-12-20) 手工补记一条无秒数旧事。\n"
        "- [20:15:00] (下雨了) 傍晚雨停后去散步。\n"
        "- [22:00:00] (hermes) [wander] 想起快门线借出还没还回来。\n"
    )
    diary_file.write_text(raw_disk + extra_lines, encoding="utf-8")

    parsed_entries = parse_diary_file_entries(diary_file, "public")
    assert len(parsed_entries) == 4
    assert parsed_entries[0]["occurred_hint"] == "12-22"
    assert parsed_entries[0]["author"] == "hermes"
    assert "(事发:" not in parsed_entries[0]["content"]
    assert parsed_entries[1]["time_hm"] == "11:15"
    assert parsed_entries[1]["occurred_hint"] == "2026-12-20"
    assert parsed_entries[2]["occurred_hint"] == ""
    assert parsed_entries[2]["author"] == ""
    assert parsed_entries[2]["content"].startswith("(下雨了)")
    assert parsed_entries[3]["kind"] == "wander"
    assert parsed_entries[3]["occurred_hint"] == ""

    assert parse_diary_entry_line("- [09:05:00] (事发: 前几天) 补记旧事")["occurred_hint"] == "前几天"  # type: ignore[index]

    # 3) search_diary 返回 occurred_hint
    reindex_diary_only(isolated_env, diary_file)
    d_res = search_diary(isolated_env, "银色快门线 小陈", k=5, min_score=0.1)
    assert d_res["hits"]
    hit0 = next(h for h in d_res["hits"] if "小陈" in h["content"])
    assert hit0["occurred_hint"] == "12-22"
    assert "(事发:" not in hit0["content"]


# ---------------------------------------------------------------------------
# 2. focus_guard.py: 误判消除、回忆词中性化、chat 强工程切回与 resolve_domain_filter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "kwargs", "expected_allow", "expected_reason", "expected_focused"),
    [
        ("麻烦审查支付网关接口", {}, False, "focused_work", True),
        ("劳烦核对一下数据库脚本", {}, False, "focused_work", True),
        ("整理一下网关排障经验积累文档", {}, False, "focused_work", True),
        ("还记得支付网关接口是怎么修复的吗", {}, False, "focused_work", True),
        ("上次那个 SQLite 并发报错记得吗", {}, False, "focused_work", True),
        (
            "先停一下插个正事，麻烦审查一下支付网关重试接口，还记得上次超时防重扣是怎么定的吗？",
            {"mode": "chat"},
            False,
            "focused_work",
            True,
        ),
        ("麻烦审查支付网关接口", {"mode": "chat"}, False, "focused_work", True),
        ("帮我排查一下接口超时报错", {"channel": "qq"}, False, "focused_work", True),
        ("今天真的好烦啊，什么都不顺", {}, True, "personal_cue", False),
        ("有点心烦，陪我聊会儿", {}, True, "personal_cue", False),
        ("刚加完班有点累", {}, True, "personal_cue", False),
        ("还记得上次我们去海边看日落吗", {}, True, "personal_cue", False),
        ("把网关重启一下，我有点心累", {"mode": "chat"}, True, "personal_cue", False),
    ],
)
def test_focus_guard_false_positives_and_domain_filter(
    query: str,
    kwargs: dict[str, Any],
    expected_allow: bool,
    expected_reason: str,
    expected_focused: bool,
) -> None:
    allow, reason, _eff_q, _cap = evaluate_diary_recall(query, **kwargs)
    assert allow is expected_allow
    assert reason == expected_reason
    assert should_recall_diary(query, **kwargs) == (expected_allow, expected_reason)

    dom = resolve_domain_filter(query, **kwargs)
    assert dom["focused_work"] is expected_focused
    assert dom["allow_diary"] is expected_allow
    assert dom["diary_reason"] == expected_reason
    if expected_focused:
        assert dom["exclude_domains"] == frozenset({"daily"})
    else:
        assert dom["exclude_domains"] == frozenset()


# ---------------------------------------------------------------------------
# 3. retrieve.py: 小节级召回、同页双节入选、inferred 前缀、域排除与小节冷却
# ---------------------------------------------------------------------------


def test_section_level_recall_two_sections_and_inferred_prefix(isolated_env: AppConfig) -> None:
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/FACT-02-日常.md",
        (
            "---\n"
            "type: fact\n"
            "title: 日常偏好总表\n"
            "summary: 整页总括摘要不应替代具体小节正文\n"
            "---\n"
            "# FACT-02-日常\n\n"
            "<!-- agentbrain:managed:start -->\n"
            "### 饮品\n"
            "<!-- section_key: 日常.饮品 -->\n"
            "平时偏爱热乌龙茶，不加糖也不加奶盖。\n\n"
            "### 摄影\n"
            "<!-- section_key: 日常.摄影 -->\n"
            "拍星轨固定用银色快门线，平时收在帆布袋外侧口袋里。\n\n"
            "### 睡眠猜测\n"
            "<!-- section_key: 日常.睡眠 -->\n"
            "<!-- fact_kind: inferred -->\n"
            "下雨天似乎更容易在午后犯困打盹。\n"
            "<!-- agentbrain:managed:end -->\n"
        ),
    )
    reindex(isolated_env)

    # 1) 单次检索同时命中同一篇 FACT-02-日常 的两个不同高分小节（上限 2 个）
    res_both = search_notes(isolated_env, "热乌龙茶 银色快门线 帆布袋", k_override=5)
    hits_both = [h for h in res_both["hits"] if h["path"].endswith("FACT-02-日常.md")]
    assert len(hits_both) == 2
    sec_keys = {h["section_key"] for h in hits_both}
    assert sec_keys == {"日常.饮品", "日常.摄影"}
    by_sec = {h["section_key"]: h for h in hits_both}
    assert by_sec["日常.摄影"]["section_heading"] == "摄影"
    assert "银色快门线" in by_sec["日常.摄影"]["section_excerpt"]
    assert "整页总括摘要" not in by_sec["日常.摄影"]["section_excerpt"]
    assert len(by_sec["日常.摄影"]["section_excerpt"]) <= 140
    assert by_sec["日常.摄影"]["domain"] == "daily"

    # 2) inferred 小节自动加 `[印象/待印证] ` 前缀
    res_inf = search_notes(isolated_env, "下雨天 午后犯困打盹", k_override=5)
    inf_hit = next(h for h in res_inf["hits"] if h["section_key"] == "日常.睡眠")
    assert inf_hit["fact_kind"] == "inferred"
    assert inf_hit["section_excerpt"].startswith("[印象/待印证] ")
    assert inf_hit["summary"].startswith("[印象/待印证] ")

    # 3) exclude_domains={"daily"} 屏蔽日常页（含 trigger），显式点名标题时放行
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Entities/STATE.md",
        "---\ntype: entity\nkeys: [\"网关\"]\n---\n# STATE\n### 现在\n刚陪他查完网关，准备喝口水。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Decisions/ADR-20-支付网关.md",
        "---\ntype: decision\n---\n# ADR-20-支付网关\n支付网关超时重试采用幂等令牌防重扣。\n",
    )
    reindex(isolated_env)

    res_work = search_notes(
        isolated_env,
        "审查支付网关重试幂等令牌与银色快门线",
        exclude_domains=frozenset({"daily"}),
    )
    work_paths = [h["path"] for h in res_work["hits"]]
    assert "20_LongTerm/Decisions/ADR-20-支付网关.md" in work_paths
    assert "20_LongTerm/Entities/STATE.md" not in work_paths
    assert "20_LongTerm/Facts/FACT-02-日常.md" not in work_paths

    # 显式点名 STATE 或 FACT-02-日常 时允许穿透
    res_explicit = search_notes(
        isolated_env,
        "看看 STATE 和 FACT-02-日常 里的银色快门线",
        exclude_domains=frozenset({"daily"}),
    )
    exp_paths = {h["path"] for h in res_explicit["hits"]}
    assert "20_LongTerm/Entities/STATE.md" in exp_paths
    assert "20_LongTerm/Facts/FACT-02-日常.md" in exp_paths


# ---------------------------------------------------------------------------
# 4. server.py: 小节冷却、工作焦点栈穿插恢复、40_Media 过滤、time_gap 与去硬编码
# ---------------------------------------------------------------------------


def test_server_section_cooldown_and_invalidation(isolated_env: AppConfig) -> None:
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/FACT-02-日常.md",
        (
            "---\ntype: fact\n---\n# FACT-02-日常\n"
            "### 饮品\n<!-- section_key: 日常.饮品 -->\n平时偏爱热乌龙茶不加糖。\n\n"
            "### 摄影\n<!-- section_key: 日常.摄影 -->\n拍星轨固定用银色快门线。\n"
        ),
    )
    reindex(isolated_env)
    svc = BrokerService(isolated_env)

    # 第 1 轮问饮品 -> 命中 日常.饮品
    r1 = svc.search({"query": "平时喝什么热乌龙茶", "session_id": "s-cd"}, client_id="hermes", can_casual=True)
    assert [h["section_key"] for h in r1["hits"]] == ["日常.饮品"]

    # 第 2 轮紧接着问同页另一小节摄影 -> 绝不被整页冷却连坐拦截！
    r2 = svc.search({"query": "拍星轨用什么银色快门线", "session_id": "s-cd"}, client_id="hermes", can_casual=True)
    assert [h["section_key"] for h in r2["hits"]] == ["日常.摄影"]

    # 第 3 轮重复问饮品 -> 该小节仍在冷却期内被拦截
    r3 = svc.search({"query": "平时喝什么热乌龙茶", "session_id": "s-cd"}, client_id="hermes", can_casual=True)
    assert all(h["section_key"] != "日常.饮品" for h in r3["hits"])

    # 纠错/失效清理冷却后立即可重召回
    cleared = svc.invalidate_search_cooldowns()
    assert cleared >= 1
    r4 = svc.search({"query": "平时喝什么热乌龙茶", "session_id": "s-cd"}, client_id="hermes", can_casual=True)
    assert [h["section_key"] for h in r4["hits"]] == ["日常.饮品"]


def test_server_work_interleaving_focus_stack_and_media_domain_firewall(isolated_env: AppConfig) -> None:
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Decisions/ADR-21-网关重试.md",
        (
            "---\ntype: decision\n---\n# ADR-21-网关重试\n"
            "1、超时防重扣使用唯一请求流水号；2、二级熔断阈值为连续 5 次 502。\n"
        ),
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Entities/STATE.md",
        "---\ntype: entity\nkeys: [\"网关\"]\n---\n# STATE\n### 现在\n窝在椅子里听歌。\n",
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/FACT-02-日常.md",
        "---\ntype: fact\n---\n# FACT-02-日常\n### 饮品\n<!-- section_key: 日常.饮品 -->\n最爱喝桂花乌龙茶。\n",
    )
    append_diary(
        isolated_env,
        ledger="private",
        content="昨晚聊网关的时候其实有点犯困，想喝桂花乌龙茶。",
        can_casual=True,
    )

    # 构造一张生活媒体卡与一张工作架构媒体卡（符合 media.py parse_media_card 契约）
    media_dir = isolated_env.profile_dir / "40_Media" / "2026-12"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "life.jpg").write_bytes(b"fake-jpg-1")
    (media_dir / "arch.jpg").write_bytes(b"fake-jpg-2")
    today_iso = dt.date.today().isoformat()
    _write_note(
        media_dir / "media-life.md",
        (
            "---\n"
            "type: media\n"
            "media_id: m-life\n"
            "media_type: image\n"
            "asset: life.jpg\n"
            "sha256: a1\n"
            "size_bytes: 10\n"
            f"created: '{today_iso}'\n"
            "title: 周末桂花乌龙拍立得\n"
            "tags: [生活]\n"
            "related: [FACT-02-日常]\n"
            "---\n"
            "# 周末桂花乌龙拍立得\n\n"
            "### 为什么留它\n"
            "支付网关重试接口排障后泡茶拍的纪念照\n\n"
            "### 画面速写\n"
            "桌上的桂花乌龙茶杯与支付网关重试接口超时防重扣笔记背景\n"
        ),
    )
    _write_note(
        media_dir / "media-arch.md",
        (
            "---\n"
            "type: media\n"
            "media_id: m-arch\n"
            "media_type: image\n"
            "asset: arch.jpg\n"
            "sha256: a2\n"
            "size_bytes: 10\n"
            f"created: '{today_iso}'\n"
            "title: 支付网关重试时序图\n"
            "tags: [work, architecture]\n"
            "related: [PROJ-01-支付网关]\n"
            "---\n"
            "# 支付网关重试时序图\n\n"
            "### 为什么留它\n"
            "支付网关重试接口超时防重扣幂等参考架构图\n\n"
            "### 画面速写\n"
            "支付网关重试接口超时防重扣与幂等令牌校验时序\n"
        ),
    )
    reindex(isolated_env)
    reindex_diary_only(isolated_env)
    reindex_media_only(isolated_env)

    svc = BrokerService(isolated_env)

    # Turn 1: 专注工作提问（含「麻烦」「还记得」「上次」高危词，chat 模式下同样零日常泄漏）
    t1 = svc.search(
        {
            "query": "先停一下插个正事，麻烦审查一下支付网关重试接口，还记得上次超时防重扣是怎么定的吗？",
            "session_id": "sess-interleave",
            "inject": True,
            "include_diary": "auto",
            "include_media": "auto",
            "mode": "chat",
        },
        client_id="hermes",
        can_casual=True,
    )
    t1_paths = [h["path"] for h in t1["hits"]]
    assert "20_LongTerm/Decisions/ADR-21-网关重试.md" in t1_paths
    assert "20_LongTerm/Entities/STATE.md" not in t1_paths
    assert "20_LongTerm/Facts/FACT-02-日常.md" not in t1_paths
    assert "diary_hits" not in t1
    media_ids = [m["media_id"] for m in t1.get("media_hits", [])]
    assert "m-life" not in media_ids
    assert "m-arch" in media_ids

    # Turn 2: 中途穿插一句纯闲聊
    t2 = svc.search(
        {
            "query": "先歇口气，刚泡了一杯桂花乌龙茶，有点累",
            "session_id": "sess-interleave",
            "inject": True,
            "include_diary": "auto",
            "mode": "chat",
        },
        client_id="hermes",
        can_casual=True,
    )
    assert any("FACT-02-日常.md" in h["path"] for h in t2["hits"])

    # Turn 3: 短指代恢复工作（「继续刚才第二条」）-> 自动补全挂起工作词并豁免该工作笔记冷却！
    t3 = svc.search(
        {
            "query": "继续刚才第二条",
            "session_id": "sess-interleave",
            "inject": True,
            "include_diary": "auto",
            "mode": "chat",
        },
        client_id="hermes",
        can_casual=True,
    )
    t3_paths = [h["path"] for h in t3["hits"]]
    assert "20_LongTerm/Decisions/ADR-21-网关重试.md" in t3_paths
    assert "20_LongTerm/Entities/STATE.md" not in t3_paths
    assert "diary_hits" not in t3


def test_time_gap_uses_human_turn_and_ignores_background_state_writes(isolated_env: AppConfig) -> None:
    now_utc = dt.datetime.now(dt.timezone.utc)
    two_hours_ago = now_utc - dt.timedelta(minutes=125)
    pstore = ProactiveStore.from_app_config(isolated_env, clock=ManualClock(two_hours_ago))
    pstore.ingest_event(
        client="hermes",
        session_id="s-gap",
        event_id="ev-human-1",
        event_kind="human_turn",
        content="User: 晚上好\nAssistant: 晚上好呀",
        occurred_at=two_hours_ago,
    )
    # 随后模拟刚刚发生的后台 STATE.md 写入、reference_only 事件与 reindex
    pstore.ingest_event(
        client="hermes",
        session_id="s-gap",
        event_id="ev-bg-1",
        event_kind="reference_only",
        content="[Delegation] background task",
        occurred_at=now_utc,
    )
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Entities/STATE.md",
        "---\ntype: entity\n---\n# STATE\n### 现在\n后台刚刚刷新了状态。\n",
    )
    reindex(isolated_env)

    svc = BrokerService(isolated_env)
    ctx = svc.persona_context({"parts": "time_gap"}, can_casual=True)
    tg = ctx["time_gap"]
    assert tg["minutes"] is not None and tg["minutes"] >= 120
    assert tg["last_human_interaction_at"] == two_hours_ago.isoformat(timespec="seconds")
    assert tg["last_activity_at"] == tg["last_human_interaction_at"]
    assert tg["last_background_activity_at"] is not None
    assert tg["last_background_activity_at"] > tg["last_human_interaction_at"]


# ---------------------------------------------------------------------------
# 5. Phase 4 SERA Overlay 钩子 + Hermes 插件渲染 + 去硬编码扫描
# ---------------------------------------------------------------------------


def test_cognition_hook_and_hermes_prefetch_rendering(
    isolated_env: AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_note(
        isolated_env.profile_dir / "20_LongTerm/Facts/FACT-02-日常.md",
        (
            "---\ntype: fact\nsummary: 整页泛化摘要\n---\n# FACT-02-日常\n"
            "### 摄影\n<!-- section_key: 日常.摄影 -->\n拍星轨用银色快门线，放在帆布袋里。\n"
        ),
    )
    append_diary(
        isolated_env,
        ledger="public",
        content="他说银色快门线借给了小陈。",
        occurred_hint="12-22",
        now=dt.datetime(2026, 12, 25, 10, 30, 0),
    )
    reindex(isolated_env)
    reindex_diary_only(isolated_env)

    # 注入轻量 fake agentbrain.cognition 验证 server.py 跨层调用契约
    observed_calls: list[dict[str, Any]] = []
    fake_cog = types.ModuleType("agentbrain.cognition")

    def fake_observe_turn_feedback(cfg: AppConfig, user_text: str, *, client_id: str = "", session_id: str = "") -> dict[str, Any]:
        observed_calls.append({"fn": "observe", "text": user_text, "client_id": client_id, "session_id": session_id})
        return {"polarity": "neutral"}

    def fake_recall_cognitive_overlay(
        cfg: AppConfig,
        query: str,
        *,
        client_id: str = "",
        session_id: str = "",
        focused_work: bool = False,
        explicit_resume: bool = False,
    ) -> dict[str, Any]:
        observed_calls.append(
            {
                "fn": "recall",
                "query": query,
                "focused_work": focused_work,
                "explicit_resume": explicit_resume,
            }
        )
        return {
            "stance_block": "- [临界悬停感] 惯性陷阱：把结局写满说透 → 校准支点：停在门把手压下一半的临界瞬间。",
            "pursuit_block": "- 手稿《双结局微对照》(10_Working/Activities/ending-contrast/v2_applied.md)",
        }

    fake_cog.observe_turn_feedback = fake_observe_turn_feedback  # type: ignore[attr-defined]
    fake_cog.recall_cognitive_overlay = fake_recall_cognitive_overlay  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "agentbrain.cognition", fake_cog)
    import agentbrain as ab_pkg
    monkeypatch.setattr(ab_pkg, "cognition", fake_cog, raising=False)

    svc = BrokerService(isolated_env)
    mod = _load_hermes_plugin()
    provider = mod.ObsidianBrokerMemoryProvider()

    def fake_http(method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 1.5) -> dict[str, Any]:
        if path == "/v1/search":
            return svc.search(payload or {}, client_id="hermes", can_casual=True)
        return {}

    monkeypatch.setattr(provider, "_http_json", fake_http)
    out = provider.prefetch("银色快门线借给小陈的事", session_id="sess-sera")

    assert "[MEMORY_INDEX]" in out
    assert "- FACT-02-日常 › 摄影 — 拍星轨用银色快门线，放在帆布袋里。" in out
    assert "[RECALLED_MOMENTS]" in out
    assert "- [记于 2026-12-25 · 事发 12-22] 他说银色快门线借给了小陈。" in out
    assert "[INTERNAL_STANCE]（仅指导本轮切入分寸，勿在回复中复述规则字面；自然融进当下口语判断，不要因此写成分点长文或刻意自省）" in out
    assert "停在门把手压下一半的临界瞬间" in out
    assert "[PURSUIT_WHISPER]（我后台真实落盘的手稿线索）" in out
    assert "v2_applied.md" in out
    assert [c["fn"] for c in observed_calls] == ["observe", "recall"]

    # 零命中 FTS 但有 SERA stance_block 时（零共享名词跨域迁移）同样必须正常注入！
    out_zero_noun = provider.prefetch("小说结局门把手压下一半戛然而止选哪个", session_id="sess-sera")
    assert "[INTERNAL_STANCE]" in out_zero_noun
    assert "[PURSUIT_WHISPER]" in out_zero_noun

    # sync_turn 清洗正则必须剥离新增的 [INTERNAL_STANCE] 与 [PURSUIT_WHISPER] 防止回流自激
    wrapped = f"{out_zero_noun}\n\n我选门把手压下一半那一版。"
    stripped = mod._strip_thinking_and_memory(wrapped)
    assert "[INTERNAL_STANCE]" not in stripped
    assert "[PURSUIT_WHISPER]" not in stripped
    assert "我选门把手压下一半那一版。" in stripped


def test_persona_dynamic_whitelist_and_zero_hardcoded_lily_in_phase1_files(isolated_env: AppConfig) -> None:
    @dataclass(frozen=True)
    class _CustomPersona:
        enabled: bool = True
        agent_name: str = "Nova"
        self_pronoun: str = "我"
        user_chat_pronoun: str = "你"
        user_diary_label: str = "搭档"
        forbidden_self_pronouns: tuple[str, ...] = ()
        entity_whitelist: tuple[str, ...] = ("STATE.md", "BOX.md", "_Overview.md", "COGNITION.md")
        cognition_file: str = "COGNITION.md"

    custom_mem = replace(isolated_env.memory, profile="nova")
    object.__setattr__(custom_mem, "persona", _CustomPersona())
    custom_cfg = replace(isolated_env, memory=custom_mem)
    (custom_cfg.profile_dir / "20_LongTerm/Entities").mkdir(parents=True, exist_ok=True)

    svc = BrokerService(custom_cfg)
    ctx = svc.persona_context({"parts": "time_gap"}, can_casual=True)
    assert "我（Nova）" in ctx["perspective_note"]
    assert "「搭档」" in ctx["perspective_note"]

    # Nova.md 与 COGNITION.md 均在动态实体白名单内可写
    ident = AuthIdentity(client_id="hermes", domain="shared", can_casual=True)
    w_res = svc.write_note(
        {"type": "entity", "title": "Nova", "content": "Nova 的自我记录。"},
        identity=ident,
    )
    assert w_res["ok"] is True
    assert w_res["path"] == "20_LongTerm/Entities/Nova.md"

    # 静态扫描本组负责的 6 个生产源码文件：0 处硬编码 Lily / lily / Lily.md
    owned_files = [
        _REPO_ROOT / "agentbrain" / "index.py",
        _REPO_ROOT / "agentbrain" / "diary.py",
        _REPO_ROOT / "agentbrain" / "focus_guard.py",
        _REPO_ROOT / "agentbrain" / "retrieve.py",
        _REPO_ROOT / "agentbrain" / "server.py",
        _PLUGIN_PATH,
    ]
    pat = re.compile(r"lily", re.IGNORECASE)
    for fpath in owned_files:
        text = fpath.read_text(encoding="utf-8")
        matches = pat.findall(text)
        assert not matches, f"{fpath} 仍残留硬编码 lily 字样: {matches}"
