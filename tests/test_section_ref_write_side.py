"""小节引用戳的写入侧（复盘更新也算引用）——Lily 验收时补的用例。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from agentbrain.config import load_config
from agentbrain.index import (
    init_db,
    reindex,
    section_snapshot,
    touch_sections_access,
)

PAGE = """---
type: fact
title: 测试页
---
# 测试页

<!-- agentbrain:managed:start -->
### 甲小节
<!-- section_key: 页.甲 -->

甲小节正文 v1。

### 乙小节
<!-- section_key: 页.乙 -->

乙小节正文 v1。
<!-- agentbrain:managed:end -->
"""

PAGE_V2 = PAGE.replace("甲小节正文 v1。", "甲小节正文 v2。")

REL = "20_LongTerm/Facts/FACT-99-测试页.md"


def _prepare(tmp_path: Path):
    vault = tmp_path / "vault"
    profile_dir = vault / "profiles" / "t"
    (profile_dir / "20_LongTerm" / "Facts").mkdir(parents=True)
    (profile_dir / REL).write_text(PAGE, encoding="utf-8")
    broker_yaml = tmp_path / "broker.yaml"
    broker_yaml.write_text(
        "\n".join(
            [
                f'vault_root: "{vault.as_posix()}"',
                f'soul_path: "{(tmp_path / "SOUL.md").as_posix()}"',
                "port: 18998",
                "role: primary",
                f'index_dir: "{(tmp_path / "index").as_posix()}"',
                f'rev_dir: "{(tmp_path / "rev").as_posix()}"',
                f'state_dir: "{(tmp_path / "state").as_posix()}"',
                f'audit_dir: "{(tmp_path / "audit").as_posix()}"',
                f'log_dir: "{(tmp_path / "logs").as_posix()}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (profile_dir / "memory.yaml").write_text(
        "\n".join(["schema: 1", "profile: t", ""]), encoding="utf-8"
    )
    cfg = load_config(broker_yaml, profile="t")
    init_db(cfg)
    reindex(cfg)
    return cfg, profile_dir


def test_section_snapshot_detects_changed_section_only() -> None:
    before = section_snapshot(PAGE, "测试页")
    after = section_snapshot(PAGE_V2, "测试页")
    assert set(before) == {"页.甲", "页.乙"}
    assert before["页.甲"] != after["页.甲"]
    assert before["页.乙"] == after["页.乙"]


def test_touch_sections_access_as_update_sets_both_timestamps(tmp_path: Path) -> None:
    cfg, _ = _prepare(tmp_path)
    ts = 1_790_000_000_000_000
    touch_sections_access(cfg, [(REL, "页.甲")], now_us=ts // 2)
    with sqlite3.connect(cfg.broker.db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT last_ref_us, last_update_us FROM sections WHERE note_path = ? AND section_key = '页.甲'",
            (REL,),
        ).fetchone()
    assert int(row["last_ref_us"]) == ts // 2
    assert int(row["last_update_us"]) == 0

    touch_sections_access(cfg, [(REL, "页.甲")], now_us=ts, as_update=True)
    with sqlite3.connect(cfg.broker.db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT last_ref_us, last_update_us FROM sections WHERE note_path = ? AND section_key = '页.甲'",
            (REL,),
        ).fetchone()
        other = conn.execute(
            "SELECT last_ref_us, last_update_us FROM sections WHERE note_path = ? AND section_key = '页.乙'",
            (REL,),
        ).fetchone()
    assert int(row["last_ref_us"]) == ts
    assert int(row["last_update_us"]) == ts
    # 同页未被写入的小节不受影响
    assert int(other["last_ref_us"]) == 0
    assert int(other["last_update_us"]) == 0
