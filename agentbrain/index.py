"""SQLite FTS5 增量索引模块（WAL 模式 + external content FTS5 + 事实键收敛）。"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

from agentbrain.atomic import atomic_write_json
from agentbrain.config import AppConfig
from agentbrain.parse import parse_note
from agentbrain.segment import segment_for_index

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    type TEXT,
    tags TEXT,
    status TEXT,
    category TEXT,
    confidence REAL,
    fact_key TEXT,
    valid_from TEXT,
    valid_to TEXT,
    episode TEXT,
    created TEXT,
    updated TEXT,
    last_activated TEXT,
    access_count INTEGER DEFAULT 0,
    pinned INTEGER DEFAULT 0,
    source TEXT,
    keys_json TEXT DEFAULT '[]',
    keys2_json TEXT DEFAULT '[]',
    trigger_order INTEGER DEFAULT 100,
    fm_json TEXT NOT NULL,
    mtime REAL NOT NULL,
    hash TEXT NOT NULL,
    last_access_us INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    text TEXT NOT NULL,
    seg TEXT NOT NULL,
    section_key TEXT,
    section_heading TEXT
);

CREATE TABLE IF NOT EXISTS sections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    note_path TEXT NOT NULL,
    section_key TEXT NOT NULL,
    heading TEXT NOT NULL,
    first_seen_us INTEGER NOT NULL DEFAULT 0,
    last_ref_us INTEGER NOT NULL DEFAULT 0,
    last_update_us INTEGER NOT NULL DEFAULT 0,
    archived_at_utc TEXT,
    UNIQUE(note_path, section_key)
);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_id INTEGER NOT NULL REFERENCES notes(id) ON DELETE CASCADE,
    dst_title TEXT NOT NULL,
    dst_id INTEGER REFERENCES notes(id) ON DELETE SET NULL,
    anchor TEXT,
    embed INTEGER NOT NULL DEFAULT 0,
    relation TEXT NOT NULL DEFAULT 'links_to',
    context_line TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rev (
    scope TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    client TEXT,
    tool TEXT,
    scope TEXT,
    allowed INTEGER NOT NULL,
    digest TEXT
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    seg,
    content='chunks',
    content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, seg) VALUES (new.id, new.seg);
END;

CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, seg) VALUES('delete', old.id, old.seg);
END;

CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, seg) VALUES('delete', old.id, old.seg);
    INSERT INTO chunks_fts(rowid, seg) VALUES (new.id, new.seg);
END;

CREATE INDEX IF NOT EXISTS idx_notes_fact_key ON notes(fact_key);
CREATE INDEX IF NOT EXISTS idx_chunks_note_id ON chunks(note_id);
CREATE INDEX IF NOT EXISTS idx_sections_path ON sections(note_path);
CREATE INDEX IF NOT EXISTS idx_links_src_id ON links(src_id);
CREATE INDEX IF NOT EXISTS idx_links_dst_id ON links(dst_id);
"""


@dataclass(frozen=True)
class ReindexStats:
    """增量索引执行结果统计。"""

    added: int
    updated: int
    skipped: int
    deleted: int
    total_notes: int
    total_chunks: int
    total_links: int
    converged_facts: int
    revision: int


@contextlib.contextmanager
def connect_db(db_path: Path) -> Iterator[sqlite3.Connection]:
    """打开 SQLite 连接（WAL + 外键 + 忙等 + 提前 checkpoint），退出时显式关闭。

    两个坑（审计实测）：
    1. `sqlite3.Connection.__exit__` 只做 commit/rollback，**不 close**。常驻 HTTP server
       里靠引用计数回收连接会攒下隐性长连接，阻塞 WAL 的 TRUNCATE checkpoint。
    2. 原实现没有 `busy_timeout`，同步脚本的 reindex 与 broker 写入撞锁时直接报错，
       被上层吞成 WARN，vault 与索引库静默漂移。`wal_autocheckpoint=200`（约 800KB）
       让 WAL 不再长到主库体积的 2 倍以上。
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA wal_autocheckpoint=200;")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_notes_columns(conn: sqlite3.Connection) -> None:
    """兼容旧库：若 notes 表缺少新字段，通过 ALTER TABLE 原位补齐而不重建库。"""
    existing_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(notes)").fetchall()
    }
    migrations = (
        ("keys_json", "TEXT DEFAULT '[]'"),
        ("keys2_json", "TEXT DEFAULT '[]'"),
        ("trigger_order", "INTEGER DEFAULT 100"),
        ("last_access_us", "INTEGER NOT NULL DEFAULT 0"),
    )
    for col_name, col_def in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE notes ADD COLUMN {col_name} {col_def}")


def _ensure_chunks_columns(conn: sqlite3.Connection) -> None:
    """兼容旧库：若 chunks 表缺少小节列或 sections 表缺失，原位补齐而不重建库。"""
    existing_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(chunks)").fetchall()
    }
    migrations = (
        ("section_key", "TEXT"),
        ("section_heading", "TEXT"),
    )
    for col_name, col_def in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE chunks ADD COLUMN {col_name} {col_def}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_path TEXT NOT NULL,
            section_key TEXT NOT NULL,
            heading TEXT NOT NULL,
            first_seen_us INTEGER NOT NULL DEFAULT 0,
            last_ref_us INTEGER NOT NULL DEFAULT 0,
            last_update_us INTEGER NOT NULL DEFAULT 0,
            archived_at_utc TEXT,
            UNIQUE(note_path, section_key)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sections_path ON sections(note_path)")


def init_db(config: AppConfig) -> Path:
    """初始化运行时目录与数据库表结构。"""
    config.broker.ensure_runtime_dirs()
    db_path = config.broker.db_path
    with connect_db(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        _ensure_notes_columns(conn)
        _ensure_chunks_columns(conn)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO rev (scope, revision, updated_at)
            VALUES (?, 0, ?)
            """,
            (config.memory.profile, now),
        )
        conn.commit()
    return db_path


# 永不进入检索索引的目录（相对 profile 根）。
# 30_Diary：只写不读的账本，只能经 diary_read 读取（受 gate 控制），
#           一旦被索引就会通过 search / prefetch 漏进模型上下文。
# 50_Inbox/new：已下线功能的遗留安全护栏，防止旧目录或外部误放的未审卡片参与检索与注入。
# 90_Archive：已退役的内容。保留是为了"不硬删"，但它的语义就是不该再被检索到。
NEVER_INDEX_DIRS = ("30_Diary", "40_Sessions", "50_Inbox/new", "90_Archive")
# 单文件级排除：BOX.md 是与他交换东西的盒子，含「保险柜」私密段，整篇不进索引、不进检索。
NEVER_INDEX_FILES = ("20_LongTerm/Entities/BOX.md",)


def _iter_profile_markdowns(profile_dir: Path) -> list[Path]:
    """扫描 profile 目录下的所有 Markdown 笔记（跳过隐藏/状态目录与禁索引目录）。"""
    if not profile_dir.exists():
        return []
    files: list[Path] = []
    for p in sorted(profile_dir.rglob("*.md")):
        rel_parts = p.relative_to(profile_dir).parts
        # 跳过 .state 等以点号开头的内部目录
        if any(part.startswith(".") for part in rel_parts):
            continue
        rel = "/".join(rel_parts)
        if any(rel == d or rel.startswith(d + "/") for d in NEVER_INDEX_DIRS):
            continue
        if rel in NEVER_INDEX_FILES:
            continue
        files.append(p)
    return files


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_str_or_none(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _as_float(val: Any, default: float = 1.0) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _as_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        return 1 if val else 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _resolve_link_targets(conn: sqlite3.Connection) -> None:
    """根据笔记标题、H1 与别名回填 links.dst_id。"""
    rows = conn.execute("SELECT id, title, fm_json FROM notes").fetchall()
    title_to_id: dict[str, int] = {}
    for row in rows:
        nid = int(row["id"])
        title_to_id[str(row["title"]).lower()] = nid
        try:
            fm = json.loads(row["fm_json"])
        except json.JSONDecodeError:
            fm = {}
        aliases = fm.get("aliases") or []
        if isinstance(aliases, list):
            for alias in aliases:
                if alias:
                    title_to_id.setdefault(str(alias).strip().lower(), nid)

    link_rows = conn.execute("SELECT id, dst_title FROM links").fetchall()
    for lrow in link_rows:
        dst_title = str(lrow["dst_title"]).strip().lower()
        dst_id = title_to_id.get(dst_title)
        conn.execute(
            "UPDATE links SET dst_id = ? WHERE id = ?",
            (dst_id, int(lrow["id"])),
        )


def _converge_fact_keys(conn: sqlite3.Connection) -> int:
    """按 fact_key 分组收敛：同键保留 created 最新一条，其余标 superseded_by（不删文件）。"""
    rows = conn.execute(
        """
        SELECT id, title, fact_key, created, updated, fm_json
        FROM notes
        WHERE fact_key IS NOT NULL AND TRIM(fact_key) != ''
        """
    ).fetchall()

    groups: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault(str(r["fact_key"]).strip(), []).append(r)

    converged = 0
    for _key, items in groups.items():
        if len(items) <= 1:
            continue
        # 按 created 降序、updated 降序、id 降序选出最新一条
        sorted_items = sorted(
            items,
            key=lambda r: (
                str(r["created"] or ""),
                str(r["updated"] or ""),
                int(r["id"]),
            ),
            reverse=True,
        )
        newest = sorted_items[0]
        newest_ref = f"[[{newest['title']}]]"
        for old in sorted_items[1:]:
            fm = json.loads(old["fm_json"])
            if fm.get("superseded_by") != newest_ref:
                fm["superseded_by"] = newest_ref
                conn.execute(
                    "UPDATE notes SET fm_json = ? WHERE id = ?",
                    (json.dumps(fm, ensure_ascii=False), int(old["id"])),
                )
                converged += 1
    return converged


def reindex(config: AppConfig) -> ReindexStats:
    """对当前 profile 执行增量索引，清理已删除笔记并执行事实键收敛。"""
    db_path = init_db(config)
    profile_dir = config.profile_dir
    md_files = _iter_profile_markdowns(profile_dir)

    added = 0
    updated = 0
    skipped = 0
    deleted = 0

    with connect_db(db_path) as conn:
        _ensure_notes_columns(conn)
        _ensure_chunks_columns(conn)
        reindex_now_us = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
        existing_rows = conn.execute("SELECT id, path, mtime, hash FROM notes").fetchall()
        existing_by_path: dict[str, sqlite3.Row] = {str(r["path"]): r for r in existing_rows}
        seen_paths: set[str] = set()

        for file_path in md_files:
            rel_path = file_path.relative_to(profile_dir).as_posix()
            seen_paths.add(rel_path)
            stat = file_path.stat()
            mtime = float(stat.st_mtime)

            prev = existing_by_path.get(rel_path)
            needs_section_backfill = False
            if prev is not None:
                null_sec_row = conn.execute(
                    "SELECT 1 FROM chunks WHERE note_id = ? AND section_key IS NULL LIMIT 1",
                    (int(prev["id"]),),
                ).fetchone()
                needs_section_backfill = null_sec_row is not None

            if prev is not None and not needs_section_backfill and abs(float(prev["mtime"]) - mtime) < 1e-6:
                skipped += 1
                continue

            raw_text = file_path.read_text(encoding="utf-8")
            content_hash = _sha256_text(raw_text)
            if prev is not None and not needs_section_backfill and str(prev["hash"]) == content_hash:
                # 仅 mtime 变动但内容未变，更新 mtime 后跳过重建
                conn.execute(
                    "UPDATE notes SET mtime = ? WHERE id = ?",
                    (mtime, int(prev["id"])),
                )
                skipped += 1
                continue

            parsed = parse_note(file_path, raw_text)
            fm = parsed.frontmatter
            tags_val = fm.get("tags") or []
            tags_json = json.dumps(tags_val if isinstance(tags_val, list) else [tags_val], ensure_ascii=False)
            keys_json = json.dumps(parsed.keys, ensure_ascii=False)
            keys2_json = json.dumps(parsed.keys2, ensure_ascii=False)
            trigger_order = parsed.order
            fm_json = json.dumps(fm, ensure_ascii=False)

            if prev is None:
                cur = conn.execute(
                    """
                    INSERT INTO notes (
                        path, title, type, tags, status, category, confidence,
                        fact_key, valid_from, valid_to, episode,
                        created, updated, last_activated, access_count, pinned, source,
                        keys_json, keys2_json, trigger_order,
                        fm_json, mtime, hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rel_path,
                        parsed.title,
                        _as_str_or_none(fm.get("type")),
                        tags_json,
                        _as_str_or_none(fm.get("status")),
                        _as_str_or_none(fm.get("category")),
                        _as_float(fm.get("confidence"), 1.0),
                        _as_str_or_none(fm.get("fact_key")),
                        _as_str_or_none(fm.get("valid_from")),
                        _as_str_or_none(fm.get("valid_to")),
                        _as_str_or_none(fm.get("episode")),
                        _as_str_or_none(fm.get("created")),
                        _as_str_or_none(fm.get("updated")),
                        _as_str_or_none(fm.get("last_activated")),
                        _as_int(fm.get("access_count"), 0),
                        _as_int(fm.get("pinned"), 0),
                        _as_str_or_none(fm.get("source")),
                        keys_json,
                        keys2_json,
                        trigger_order,
                        fm_json,
                        mtime,
                        content_hash,
                    ),
                )
                note_id = int(cur.lastrowid)
                added += 1
            else:
                note_id = int(prev["id"])
                conn.execute(
                    """
                    UPDATE notes SET
                        title = ?, type = ?, tags = ?, status = ?, category = ?, confidence = ?,
                        fact_key = ?, valid_from = ?, valid_to = ?, episode = ?,
                        created = ?, updated = ?, last_activated = ?, access_count = ?,
                        pinned = ?, source = ?, keys_json = ?, keys2_json = ?, trigger_order = ?,
                        fm_json = ?, mtime = ?, hash = ?
                    WHERE id = ?
                    """,
                    (
                        parsed.title,
                        _as_str_or_none(fm.get("type")),
                        tags_json,
                        _as_str_or_none(fm.get("status")),
                        _as_str_or_none(fm.get("category")),
                        _as_float(fm.get("confidence"), 1.0),
                        _as_str_or_none(fm.get("fact_key")),
                        _as_str_or_none(fm.get("valid_from")),
                        _as_str_or_none(fm.get("valid_to")),
                        _as_str_or_none(fm.get("episode")),
                        _as_str_or_none(fm.get("created")),
                        _as_str_or_none(fm.get("updated")),
                        _as_str_or_none(fm.get("last_activated")),
                        _as_int(fm.get("access_count"), 0),
                        _as_int(fm.get("pinned"), 0),
                        _as_str_or_none(fm.get("source")),
                        keys_json,
                        keys2_json,
                        trigger_order,
                        fm_json,
                        mtime,
                        content_hash,
                        note_id,
                    ),
                )
                conn.execute("DELETE FROM chunks WHERE note_id = ?", (note_id,))
                conn.execute("DELETE FROM links WHERE src_id = ?", (note_id,))
                updated += 1

            for idx, chunk_text in enumerate(parsed.chunks):
                seg = segment_for_index(chunk_text)
                sec_key, sec_heading = (
                    parsed.chunk_sections[idx]
                    if idx < len(parsed.chunk_sections)
                    else ("", "")
                )
                conn.execute(
                    "INSERT INTO chunks (note_id, idx, text, seg, section_key, section_heading) VALUES (?, ?, ?, ?, ?, ?)",
                    (note_id, idx, chunk_text, seg, sec_key, sec_heading),
                )

            # 维护 sections 表：新行写入 first_seen_us；已有行只更新 heading，绝不清零引用/更新时间戳
            active_section_keys: set[str] = set()
            for sec in parsed.sections:
                active_section_keys.add(sec.key)
                conn.execute(
                    """
                    INSERT INTO sections (
                        note_path, section_key, heading,
                        first_seen_us, last_ref_us, last_update_us, archived_at_utc
                    ) VALUES (?, ?, ?, ?, 0, 0, NULL)
                    ON CONFLICT(note_path, section_key) DO UPDATE SET
                        heading = excluded.heading
                    """,
                    (rel_path, sec.key, sec.heading, reindex_now_us),
                )
            if active_section_keys:
                placeholders = ",".join("?" for _ in active_section_keys)
                conn.execute(
                    f"DELETE FROM sections WHERE note_path = ? AND section_key NOT IN ({placeholders})",
                    (rel_path, *sorted(active_section_keys)),
                )
            else:
                conn.execute("DELETE FROM sections WHERE note_path = ?", (rel_path,))

            for link in parsed.links:
                conn.execute(
                    """
                    INSERT INTO links (src_id, dst_title, dst_id, anchor, embed, relation, context_line)
                    VALUES (?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (
                        note_id,
                        link.dst_title,
                        link.anchor,
                        link.embed,
                        link.relation,
                        link.context_line,
                    ),
                )

        # 清理磁盘上已删除的笔记
        for old_path, old_row in existing_by_path.items():
            if old_path not in seen_paths:
                conn.execute("DELETE FROM notes WHERE id = ?", (int(old_row["id"]),))
                conn.execute("DELETE FROM sections WHERE note_path = ?", (old_path,))
                deleted += 1

        # 先取当前 revision：下面要判断「本次是否真的有任何变更」。
        rev_row = conn.execute(
            "SELECT revision FROM rev WHERE scope = ?",
            (config.memory.profile,),
        ).fetchone()
        current_rev = int(rev_row["revision"]) if rev_row else 0
        now = dt.datetime.now(dt.timezone.utc).isoformat()

        if not (added or updated or deleted) and current_rev > 0:
            # 空跑快速返回：无变更时不跑 _resolve_link_targets / _converge_fact_keys，
            # 也不写 rev 表。这两个函数会全表 UPDATE links（实测 264 行）并提交事务，
            # 而 memory-sync.ps1 每 10 分钟无条件跑一次 reindex（本机实测还会触发两次），
            # 10 小时空跑就能把 WAL 顶到主库体积的 2.3 倍。
            converged = 0
            conn.commit()
            total_notes = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
            total_chunks = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            total_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
            new_rev = current_rev
        else:
            _resolve_link_targets(conn)
            converged = _converge_fact_keys(conn)

            new_rev = current_rev + 1 if (added or updated or deleted or current_rev == 0) else current_rev
            conn.execute(
                """
                INSERT INTO rev (scope, revision, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(scope) DO UPDATE SET revision = excluded.revision, updated_at = excluded.updated_at
                """,
                (config.memory.profile, new_rev, now),
            )

            total_notes = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
            total_chunks = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            total_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
            conn.commit()

    # 同步写入 rev_dir 状态文件（revision 未变时不必重写同一个 JSON）
    if new_rev != current_rev:
        atomic_write_json(
            config.broker.rev_dir / f"{config.memory.profile}.json",
            {"scope": config.memory.profile, "revision": new_rev, "updated_at": now},
        )

    return ReindexStats(
        added=added,
        updated=updated,
        skipped=skipped,
        deleted=deleted,
        total_notes=total_notes,
        total_chunks=total_chunks,
        total_links=total_links,
        converged_facts=converged,
        revision=new_rev,
    )


def touch_notes_access(
    config: AppConfig,
    rel_paths: Iterable[str],
    *,
    now_us: int | None = None,
) -> None:
    """批量刷新笔记的 last_access_us；失败时吞掉异常并记 debug 日志（不影响检索/复盘）。"""
    clean_paths = sorted({str(p).replace("\\", "/").strip() for p in rel_paths if str(p).strip()})
    if not clean_paths:
        return
    db_path = config.broker.db_path
    if not db_path.exists():
        return
    ts_us = (
        int(now_us)
        if now_us is not None
        else int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
    )
    try:
        with connect_db(db_path) as conn:
            _ensure_notes_columns(conn)
            conn.executemany(
                "UPDATE notes SET last_access_us = MAX(COALESCE(last_access_us, 0), ?) WHERE path = ?",
                [(ts_us, p) for p in clean_paths],
            )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        _logger.debug("touch_notes_access failed (ignored): %s", exc)


def touch_sections_access(
    config: AppConfig,
    refs: Iterable[tuple[str, str]],
    *,
    now_us: int | None = None,
    as_update: bool = False,
) -> None:
    """批量刷新小节的 last_ref_us（as_update=True 时同时刷 last_update_us）。

    「被引用」包含检索命中与复盘写入两种情况：前者只刷 last_ref，后者还代表内容
    被改写，必须同时推进 last_update_us，否则写了新内容的小节仍会被 14 天时效退役。
    失败时吞掉异常并记 debug 日志（不影响检索/复盘）。
    """
    clean_refs = sorted(
        {
            (str(p).replace("\\", "/").strip(), str(k).strip())
            for p, k in refs
            if str(p).strip() and str(k).strip()
        }
    )
    if not clean_refs:
        return
    db_path = config.broker.db_path
    if not db_path.exists():
        return
    ts_us = (
        int(now_us)
        if now_us is not None
        else int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
    )
    try:
        with connect_db(db_path) as conn:
            _ensure_chunks_columns(conn)
            if as_update:
                conn.executemany(
                    "UPDATE sections SET last_ref_us = MAX(COALESCE(last_ref_us, 0), ?), "
                    "last_update_us = MAX(COALESCE(last_update_us, 0), ?) "
                    "WHERE note_path = ? AND section_key = ?",
                    [(ts_us, ts_us, p, k) for p, k in clean_refs],
                )
            else:
                conn.executemany(
                    "UPDATE sections SET last_ref_us = MAX(COALESCE(last_ref_us, 0), ?) WHERE note_path = ? AND section_key = ?",
                    [(ts_us, p, k) for p, k in clean_refs],
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        _logger.debug("touch_sections_access failed (ignored): %s", exc)


def section_snapshot(text: str, title: str = "") -> dict[str, tuple[str, str]]:
    """解析文本中的 ### 小节快照：key -> (标题, 归一化正文)。用于比对写入是否改动了某节。"""
    from agentbrain.parse import chunk_body_with_sections

    try:
        _chunks, _mapping, secs = chunk_body_with_sections(title or "note", text or "")
    except Exception:  # noqa: BLE001
        return {}
    return {s.key: (s.heading, " ".join(s.text.split())) for s in secs}


def delete_notes_from_index(config: AppConfig, rel_paths: Iterable[str]) -> int:
    """从索引库删除指定路径的 notes / chunks / links / sections 行。"""
    clean_paths = sorted({str(p).replace("\\", "/").strip() for p in rel_paths if str(p).strip()})
    if not clean_paths:
        return 0
    db_path = config.broker.db_path
    if not db_path.exists():
        return 0
    removed = 0
    with connect_db(db_path) as conn:
        _ensure_chunks_columns(conn)
        for rel in clean_paths:
            conn.execute("DELETE FROM sections WHERE note_path = ?", (rel,))
            row = conn.execute("SELECT id FROM notes WHERE path = ?", (rel,)).fetchone()
            if row is None:
                continue
            nid = int(row["id"])
            conn.execute("DELETE FROM links WHERE src_id = ? OR dst_id = ?", (nid, nid))
            conn.execute("DELETE FROM chunks WHERE note_id = ?", (nid,))
            cur = conn.execute("DELETE FROM notes WHERE id = ?", (nid,))
            removed += int(cur.rowcount)
        conn.commit()
    return removed
