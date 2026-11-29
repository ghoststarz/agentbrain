"""日记目录布局：flat 与 year_month 两种，共用同一套读写入口。"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig, ProactiveConfig
from agentbrain.diary import (
    append_diary,
    collect_recent_diary_context,
    count_diary_entries_for_date,
    diary_day_file,
    diary_rel_path,
    iter_diary_files,
    read_diary,
)


def _make_cfg(tmp_path: Path, *, layout: str) -> AppConfig:
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "lily"
    profile_dir.mkdir(parents=True, exist_ok=True)
    return AppConfig(
        broker=BrokerConfig(
            vault_root=vault,
            soul_path=tmp_path / "SOUL.md",
            port=18765,
            role="primary",
            index_dir=tmp_path / "index",
            rev_dir=tmp_path / "rev",
            state_dir=tmp_path / "state",
            audit_dir=tmp_path / "audit",
            log_dir=tmp_path / "logs",
        ),
        memory=MemoryConfig(
            profile="lily",
            clients={"hermes": {"domain": "work"}},
            diary_layout=layout,
            proactive=ProactiveConfig(enabled=True),
        ),
        broker_config_path=vault / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )


def test_diary_paths_and_roundtrip_year_month(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, layout="year_month")
    assert diary_rel_path(cfg, "public", "2026-11-29") == "30_Diary/Public/2026/11/2026-11-29.md"
    assert diary_rel_path(cfg, "private", "2026-01-05") == "30_Diary/Private/2026/01/2026-01-05.md"

    when = dt.datetime(2026, 11, 29, 22, 30, 0)
    res = append_diary(cfg, ledger="public", content="今天把日记搬进年/月目录了。", kind="daily", now=when)
    assert res.get("ok") is True
    target = diary_day_file(cfg, "public", "2026-11-29")
    assert target.exists()
    assert target.parent == cfg.profile_dir / "30_Diary" / "Public" / "2026" / "11"

    # 读取侧同一套入口：条数统计、最近日记、按天读取都要能找到
    assert count_diary_entries_for_date(cfg, ledger="public", window_id="2026-11-29") == 1
    recent = collect_recent_diary_context(
        cfg, exclude_date="2026-11-30", days=7, max_chars=4000
    )
    assert "搬进年/月目录" in recent
    got = read_diary(cfg, ledger="public", recent_days=3)
    assert any("搬进年/月目录" in e["content"] for e in got["entries"])


def test_iter_diary_files_handles_both_layouts(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, layout="year_month")
    base = cfg.profile_dir / "30_Diary" / "Public"
    (base / "2026" / "11").mkdir(parents=True)
    (base / "2026" / "11" / "2026-11-29.md").write_text("# new\n", encoding="utf-8")
    (base / "2026-10-01.md").write_text("# legacy\n", encoding="utf-8")
    names = [p.stem for p in iter_diary_files(cfg, "public")]
    assert names == ["2026-11-29", "2026-10-01"]
