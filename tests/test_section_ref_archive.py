"""小节级引用时效与自动归档测试套件。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import yaml

from agentbrain.archive import apply_section_archive, plan_section_archive
from agentbrain.cli import main as cli_main
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig, load_memory_config
from agentbrain.index import connect_db, init_db, reindex
from agentbrain.proactive import ProactiveStore
from agentbrain.retrieve import search_notes


def _make_app_config(tmp_path: Path, proactive_cfg: ProactiveConfig | None = None) -> AppConfig:
    vault_root = tmp_path / "vault"
    profile_dir = vault_root / "profiles" / "lily"
    (profile_dir / "20_LongTerm" / "Facts").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Decisions").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Projects").mkdir(parents=True, exist_ok=True)
    (profile_dir / "20_LongTerm" / "Entities").mkdir(parents=True, exist_ok=True)
    (profile_dir / "10_Working").mkdir(parents=True, exist_ok=True)

    soul_path = tmp_path / "SOUL.md"
    soul_path.write_text("# Lily\n", encoding="utf-8")

    broker = BrokerConfig(
        vault_root=vault_root,
        soul_path=soul_path,
        port=18765,
        role="primary",
        index_dir=tmp_path / "runtime" / "index",
        rev_dir=tmp_path / "runtime" / "rev",
        state_dir=tmp_path / "runtime" / "state",
        audit_dir=tmp_path / "runtime" / "audit",
        log_dir=tmp_path / "runtime" / "log",
        agy_rules_path=tmp_path / "runtime" / "GEMINI.md",
    )
    mem_yaml = profile_dir / "memory.yaml"
    mem_yaml.write_text("schema: 1\nprofile: lily\n", encoding="utf-8")
    broker_yaml = tmp_path / "broker.yaml"
    broker_yaml.write_text(
        yaml.safe_dump(
            {
                "vault_root": str(vault_root),
                "soul_path": str(soul_path),
                "port": 18765,
                "role": "primary",
                "index_dir": str(broker.index_dir),
                "rev_dir": str(broker.rev_dir),
                "state_dir": str(broker.state_dir),
                "audit_dir": str(broker.audit_dir),
                "log_dir": str(broker.log_dir),
                "agy_rules_path": str(broker.agy_rules_path),
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    memory = MemoryConfig(profile="lily", proactive=proactive_cfg or ProactiveConfig())
    return AppConfig(
        broker=broker,
        memory=memory,
        broker_config_path=broker_yaml,
        memory_config_path=mem_yaml,
    )


def _write_note(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace("\r\n", "\n"), encoding="utf-8")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sample_fact_page_a() -> str:
    return (
        "---\n"
        "type: fact\n"
        "title: 个人偏好汇总\n"
        "---\n"
        "# 个人偏好汇总\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 饮品口味\n"
        "<!-- section_key: pref_drink -->\n\n"
        "平时最常喝乌龙茶和拿铁，不喜欢太甜的饮料。独有词：星辰乌龙茶韵。\n\n"
        "### 键盘轴体\n"
        "<!-- section_key: pref_keyboard -->\n\n"
        "办公室和家里都偏好静音红轴机械键盘。独有词：静音琥珀红轴。\n\n"
        "## 关联\n"
        "- related_to [[设备清单]]\n\n"
        "## 来源\n"
        "- 来源：hermes:local-0123456789abcdef\n"
        "<!-- agentbrain:managed:end -->\n"
    )


def _sample_fact_page_b() -> str:
    return (
        "---\n"
        "type: fact\n"
        "title: 开发环境记录\n"
        "---\n"
        "# 开发环境记录\n\n"
        "<!-- agentbrain:managed:start -->\n"
        "### 本地端口规划\n"
        "<!-- section_key: env_ports -->\n\n"
        "本地代理固定使用 18765 端口。独有词：青铜端口表。\n\n"
        "### 编辑器主题\n"
        "<!-- section_key: env_theme -->\n\n"
        "夜间习惯用深色护眼主题。独有词：月光暗夜配色。\n"
        "<!-- agentbrain:managed:end -->\n"
    )


def test_01_init_and_reindex_creates_sections_table_and_rows(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/FACT-01-偏好.md", _sample_fact_page_a())
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/FACT-02-环境.md", _sample_fact_page_b())

    init_db(cfg)
    reindex(cfg)

    with connect_db(cfg.broker.db_path) as conn:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='sections'"
        ).fetchone()
        assert tbl is not None

        rows = conn.execute(
            "SELECT note_path, section_key, heading, first_seen_us, last_ref_us, last_update_us FROM sections ORDER BY note_path, section_key"
        ).fetchall()
        got = {(str(r["note_path"]), str(r["section_key"])): str(r["heading"]) for r in rows}
        assert got == {
            ("20_LongTerm/Facts/FACT-01-偏好.md", "pref_drink"): "饮品口味",
            ("20_LongTerm/Facts/FACT-01-偏好.md", "pref_keyboard"): "键盘轴体",
            ("20_LongTerm/Facts/FACT-02-环境.md", "env_ports"): "本地端口规划",
            ("20_LongTerm/Facts/FACT-02-环境.md", "env_theme"): "编辑器主题",
        }
        for r in rows:
            assert int(r["first_seen_us"]) > 0
            assert int(r["last_ref_us"]) == 0
            assert int(r["last_update_us"]) == 0


def test_02_double_reindex_preserves_last_ref_us_and_first_seen_us(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    note_path = cfg.profile_dir / "20_LongTerm/Facts/FACT-01-偏好.md"
    _write_note(note_path, _sample_fact_page_a())

    reindex(cfg)
    sentinel_ref = 1_700_000_123_456
    with connect_db(cfg.broker.db_path) as conn:
        before = conn.execute(
            "SELECT first_seen_us FROM sections WHERE note_path = ? AND section_key = ?",
            ("20_LongTerm/Facts/FACT-01-偏好.md", "pref_drink"),
        ).fetchone()
        assert before is not None
        orig_first_seen = int(before["first_seen_us"])
        conn.execute(
            "UPDATE sections SET last_ref_us = ? WHERE note_path = ? AND section_key = ?",
            (sentinel_ref, "20_LongTerm/Facts/FACT-01-偏好.md", "pref_drink"),
        )
        conn.commit()

    # 第一次重复 reindex（未改内容）
    reindex(cfg)
    # 改动标题文本后再次 reindex（触发真实重解析与 upsert）
    _write_note(note_path, _sample_fact_page_a().replace("### 饮品口味", "### 日常饮品口味"))
    reindex(cfg)

    with connect_db(cfg.broker.db_path) as conn:
        after = conn.execute(
            "SELECT heading, first_seen_us, last_ref_us FROM sections WHERE note_path = ? AND section_key = ?",
            ("20_LongTerm/Facts/FACT-01-偏好.md", "pref_drink"),
        ).fetchone()
        assert after is not None
        assert str(after["heading"]) == "日常饮品口味"
        assert int(after["first_seen_us"]) == orig_first_seen
        assert int(after["last_ref_us"]) == sentinel_ref


def test_03_fts_hit_updates_only_matched_section_last_ref_us(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/FACT-01-偏好.md", _sample_fact_page_a())
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/FACT-02-环境.md", _sample_fact_page_b())
    reindex(cfg)

    res = search_notes(cfg, "星辰乌龙茶韵")
    assert any(h["path"] == "20_LongTerm/Facts/FACT-01-偏好.md" for h in res["hits"])

    with connect_db(cfg.broker.db_path) as conn:
        rows = {
            str(r["section_key"]): int(r["last_ref_us"])
            for r in conn.execute(
                "SELECT section_key, last_ref_us FROM sections WHERE note_path = ?",
                ("20_LongTerm/Facts/FACT-01-偏好.md",),
            ).fetchall()
        }
        assert rows["pref_drink"] > 0
        assert rows["pref_keyboard"] == 0


def test_04_trigger_hit_updates_note_last_access_only_not_section(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    _write_note(
        cfg.profile_dir / "20_LongTerm/Facts/FACT-03-触发页.md",
        (
            "---\n"
            "type: fact\n"
            "title: 触发测试页\n"
            "keys:\n"
            "  - 密钥触发口令Alpha\n"
            "---\n"
            "# 触发测试页\n\n"
            "<!-- agentbrain:managed:start -->\n"
            "### 子节一\n"
            "<!-- section_key: trig_sec_1 -->\n\n"
            "正文里完全不出现那个词，只有普通描述内容。\n\n"
            "### 子节二\n"
            "<!-- section_key: trig_sec_2 -->\n\n"
            "另一段普通描述内容。\n"
            "<!-- agentbrain:managed:end -->\n"
        ),
    )
    reindex(cfg)

    res = search_notes(cfg, "密钥触发口令Alpha")
    assert len(res["hits"]) >= 1
    assert res["hits"][0]["source"] == "trigger"

    with connect_db(cfg.broker.db_path) as conn:
        note_row = conn.execute(
            "SELECT last_access_us FROM notes WHERE path = ?",
            ("20_LongTerm/Facts/FACT-03-触发页.md",),
        ).fetchone()
        assert note_row is not None
        assert int(note_row["last_access_us"]) > 0

        sec_rows = conn.execute(
            "SELECT last_ref_us FROM sections WHERE note_path = ?",
            ("20_LongTerm/Facts/FACT-03-触发页.md",),
        ).fetchall()
        assert len(sec_rows) == 2
        assert all(int(r["last_ref_us"]) == 0 for r in sec_rows)


def test_05_plan_section_archive_age_threshold(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    rel = "20_LongTerm/Facts/FACT-01-偏好.md"
    _write_note(cfg.profile_dir / rel, _sample_fact_page_a())
    reindex(cfg)

    now_us = int(dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc).timestamp() * 1_000_000)
    day_us = 86_400 * 1_000_000

    with connect_db(cfg.broker.db_path) as conn:
        # pref_drink: 15 天前首次出现且从未引用 -> 应入选
        conn.execute(
            "UPDATE sections SET first_seen_us = ?, last_ref_us = 0, last_update_us = 0 WHERE note_path = ? AND section_key = ?",
            (now_us - 15 * day_us, rel, "pref_drink"),
        )
        # pref_keyboard: 3 天前首次出现 -> 不应入选
        conn.execute(
            "UPDATE sections SET first_seen_us = ?, last_ref_us = 0, last_update_us = 0 WHERE note_path = ? AND section_key = ?",
            (now_us - 3 * day_us, rel, "pref_keyboard"),
        )
        conn.commit()

    plan = plan_section_archive(cfg, now_us, days=14)
    assert [c.section_key for c in plan] == ["pref_drink"]


def test_06_plan_section_archive_exclusions(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    two_sec_body = (
        "<!-- agentbrain:managed:start -->\n"
        "### 小节甲\n"
        "<!-- section_key: sec_a -->\n\n"
        "正文甲。\n\n"
        "### 小节乙\n"
        "<!-- section_key: sec_b -->\n\n"
        "正文乙。\n"
        "<!-- agentbrain:managed:end -->\n"
    )
    single_sec_body = (
        "<!-- agentbrain:managed:start -->\n"
        "### 唯一小节\n"
        "<!-- section_key: only_one -->\n\n"
        "只有一个受管小节时不该被归档。\n"
        "<!-- agentbrain:managed:end -->\n"
    )

    _write_note(cfg.profile_dir / "20_LongTerm/Decisions/ADR-01-架构.md", f"---\ntype: decision\n---\n{two_sec_body}")
    _write_note(cfg.profile_dir / "20_LongTerm/Projects/PROJ-01-示例.md", f"---\ntype: project\n---\n{two_sec_body}")
    _write_note(cfg.profile_dir / "10_Working/HOT.md", f"---\ntype: working\n---\n{two_sec_body}")
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/STATE.md", f"---\ntype: state\n---\n{two_sec_body}")
    _write_note(cfg.profile_dir / "20_LongTerm/Facts/FACT-99-单节.md", f"---\ntype: fact\n---\n{single_sec_body}")
    reindex(cfg)

    now_us = int(dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc).timestamp() * 1_000_000)
    old_us = now_us - 30 * 86_400 * 1_000_000
    with connect_db(cfg.broker.db_path) as conn:
        conn.execute("UPDATE sections SET first_seen_us = ?, last_ref_us = 0, last_update_us = 0", (old_us,))
        conn.commit()

    plan = plan_section_archive(cfg, now_us, days=14)
    assert plan == []


def test_07_apply_section_archive_dry_run_makes_zero_writes(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    rel = "20_LongTerm/Facts/FACT-01-偏好.md"
    src_path = cfg.profile_dir / rel
    _write_note(src_path, _sample_fact_page_a())
    reindex(cfg)

    now_utc = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
    now_us = int(now_utc.timestamp() * 1_000_000)
    day_us = 86_400 * 1_000_000
    with connect_db(cfg.broker.db_path) as conn:
        conn.execute(
            "UPDATE sections SET first_seen_us = ? WHERE note_path = ? AND section_key = ?",
            (now_us - 20 * day_us, rel, "pref_drink"),
        )
        conn.commit()

    plan = plan_section_archive(cfg, now_us, days=14)
    assert len(plan) == 1

    before_hash = _sha256(src_path)
    store = ProactiveStore.from_app_config(cfg)
    records = apply_section_archive(cfg, plan, store=store, now_utc=now_utc, dry_run=True)

    assert len(records) == 1
    assert records[0].moved is False
    assert _sha256(src_path) == before_hash
    arch_file = cfg.profile_dir / "90_Archive/20_LongTerm/Facts/FACT-01-偏好-已退役小节.md"
    assert not arch_file.exists()
    audit_file = cfg.broker.audit_dir / "archive.jsonl"
    assert not audit_file.exists()
    with connect_db(store.db_path) as sconn:
        cnt = int(sconn.execute("SELECT COUNT(*) FROM archive_log").fetchone()[0])
        assert cnt == 0


def test_08_apply_section_archive_moves_section_logs_and_reindexes(tmp_path: Path) -> None:
    cfg = _make_app_config(tmp_path)
    rel = "20_LongTerm/Facts/FACT-01-偏好.md"
    src_path = cfg.profile_dir / rel
    _write_note(src_path, _sample_fact_page_a())
    reindex(cfg)

    now_utc = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)
    now_us = int(now_utc.timestamp() * 1_000_000)
    day_us = 86_400 * 1_000_000
    with connect_db(cfg.broker.db_path) as conn:
        conn.execute(
            "UPDATE sections SET first_seen_us = ?, last_ref_us = 0 WHERE note_path = ? AND section_key = ?",
            (now_us - 20 * day_us, rel, "pref_drink"),
        )
        conn.commit()

    plan = plan_section_archive(cfg, now_us, days=14)
    assert [c.section_key for c in plan] == ["pref_drink"]

    store = ProactiveStore.from_app_config(cfg)
    records = apply_section_archive(cfg, plan, store=store, now_utc=now_utc, dry_run=False)
    assert len(records) == 1
    assert records[0].moved is True
    assert records[0].error is None

    # 原页中已移除该小节且无墓碑行，保留另一小节与关联/来源
    updated_src = src_path.read_text(encoding="utf-8")
    assert "### 饮品口味" not in updated_src
    assert "星辰乌龙茶韵" not in updated_src
    assert "### 键盘轴体" in updated_src
    assert "静音琥珀红轴" in updated_src
    assert "## 关联" in updated_src

    # 归档文件包含标题与「> 已归档（YYYY-MM-DD）：」行及原正文
    arch_file = cfg.profile_dir / "90_Archive/20_LongTerm/Facts/FACT-01-偏好-已退役小节.md"
    assert arch_file.exists()
    arch_text = arch_file.read_text(encoding="utf-8")
    assert "# 个人偏好汇总 · 已退役小节" in arch_text
    assert "### 饮品口味" in arch_text
    assert "> 已归档（2026-11-28）：上次引用 从未" in arch_text
    assert "星辰乌龙茶韵" in arch_text

    # archive_log 多一条 kind='section' 且 archive_version=2
    with connect_db(store.db_path) as sconn:
        row = sconn.execute(
            "SELECT note_path, archived_path, archive_version, kind FROM archive_log"
        ).fetchone()
        assert row is not None
        assert str(row["note_path"]) == rel
        assert str(row["archived_path"]) == "90_Archive/20_LongTerm/Facts/FACT-01-偏好-已退役小节.md"
        assert int(row["archive_version"]) == 2
        assert str(row["kind"]) == "section"

    # audit/archive.jsonl 含 kind='section' 记录
    audit_lines = (cfg.broker.audit_dir / "archive.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 1
    audit_obj = json.loads(audit_lines[0])
    assert audit_obj["kind"] == "section"
    assert audit_obj["section_key"] == "pref_drink"
    assert audit_obj["heading"] == "饮品口味"

    # reindex 后该小节独有词 0 命中，另一小节仍可命中
    res_removed = search_notes(cfg, "星辰乌龙茶韵")
    assert res_removed["hits"] == []
    res_kept = search_notes(cfg, "静音琥珀红轴")
    assert any(h["path"] == rel for h in res_kept["hits"])


def test_09_config_parsing_defaults_and_overrides(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault_cfg"
    profile_dir = vault_root / "profiles" / "lily"
    profile_dir.mkdir(parents=True, exist_ok=True)
    mem_yaml = profile_dir / "memory.yaml"

    # 缺省值校验
    mem_yaml.write_text("schema: 1\nprofile: lily\nproactive: {}\n", encoding="utf-8")
    mem_default, _ = load_memory_config(vault_root, profile="lily")
    assert mem_default.proactive.section_archive_enabled is False
    assert mem_default.proactive.section_archive_after_days == 14
    assert mem_default.proactive.section_archive_dry_run is True
    assert mem_default.proactive.section_archive_scope_prefix == "20_LongTerm/Facts/"

    # 显式配置解析校验
    mem_yaml.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "profile": "lily",
                "proactive": {
                    "section_archive_enabled": True,
                    "section_archive_after_days": 21,
                    "section_archive_dry_run": False,
                    "section_archive_scope_prefix": "20_LongTerm/Facts/Sub/",
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    mem_custom, _ = load_memory_config(vault_root, profile="lily")
    assert mem_custom.proactive.section_archive_enabled is True
    assert mem_custom.proactive.section_archive_after_days == 21
    assert mem_custom.proactive.section_archive_dry_run is False
    assert mem_custom.proactive.section_archive_scope_prefix == "20_LongTerm/Facts/Sub/"


def test_10_cli_sections_readonly_output_and_json(tmp_path: Path, capsys) -> None:
    cfg = _make_app_config(tmp_path)
    rel = "20_LongTerm/Facts/FACT-01-偏好.md"
    src_path = cfg.profile_dir / rel
    _write_note(src_path, _sample_fact_page_a())
    reindex(cfg)

    now_us = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
    old_us = now_us - 20 * 86_400 * 1_000_000
    with connect_db(cfg.broker.db_path) as conn:
        conn.execute(
            "UPDATE sections SET first_seen_us = ? WHERE note_path = ? AND section_key = ?",
            (old_us, rel, "pref_drink"),
        )
        conn.commit()

    before_hash = _sha256(src_path)
    rc = cli_main(["--config", str(cfg.broker_config_path), "sections", "--stale", "14"])
    assert rc == 0
    out = capsys.readouterr().out
    # 输出格式在 Lily 验收时改为「按页分组 + 上次引用日期 + 候选标记」（用户要的是可以
    # 逐节看到上次引用日期，旧的一行式只看得到候选）。判据仍是：候选节出现、且带日期。
    assert "20_LongTerm/Facts/FACT-01-偏好.md" in out
    assert "饮品口味 ｜ 上次引用 从未 ｜ 20 天 ← 候选" in out
    assert "候选：1 条" in out
    assert _sha256(src_path) == before_hash

    rc_json = cli_main(["--config", str(cfg.broker_config_path), "sections", "--stale", "14", "--json"])
    assert rc_json == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert data[0]["section_key"] == "pref_drink"
