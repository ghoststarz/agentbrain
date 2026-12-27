"""SQLite FTS5 增量索引模块（WAL 模式 + external content FTS5 + 事实键收敛）。"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

from agentbrain.atomic import _replace_with_retry, _unlink_with_retry, atomic_write_json
from agentbrain.config import AppConfig
from agentbrain.diary import iter_diary_files, parse_diary_file_entries
from agentbrain.media import iter_media_cards, parse_media_card
from agentbrain.parse import parse_note, sanitize_for_index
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
    domain TEXT DEFAULT '',
    fact_kind TEXT DEFAULT 'observed',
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
    fact_kind TEXT NOT NULL DEFAULT 'observed',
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

CREATE TABLE IF NOT EXISTS diary_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path TEXT NOT NULL,
    ledger TEXT NOT NULL,
    entry_date TEXT NOT NULL,
    time_hm TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'daily',
    occurred_hint TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    mtime REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_diary_entries_rel_path ON diary_entries(rel_path);
CREATE INDEX IF NOT EXISTS idx_diary_entries_date_ledger ON diary_entries(entry_date, ledger);

CREATE VIRTUAL TABLE IF NOT EXISTS diary_fts USING fts5(
    entry_id UNINDEXED,
    segmented_text
);

CREATE TABLE IF NOT EXISTS media_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id TEXT UNIQUE NOT NULL,
    card_rel_path TEXT UNIQUE NOT NULL,
    asset_rel_path TEXT NOT NULL,
    media_type TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    duration_sec REAL,
    created TEXT NOT NULL,
    source_client TEXT NOT NULL DEFAULT '',
    private INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    related_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    visual_summary TEXT NOT NULL DEFAULT '',
    mtime REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_assets_sha256 ON media_assets(sha256);
CREATE INDEX IF NOT EXISTS idx_media_assets_created ON media_assets(created);

CREATE VIRTUAL TABLE IF NOT EXISTS media_fts USING fts5(
    media_row_id UNINDEXED,
    segmented_text
);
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
def connect_db(db_path: Path, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
    """打开 SQLite 连接（外键 + 忙等 + 提前 checkpoint），退出时显式关闭。

    - `PRAGMA journal_mode=WAL;` 仅在 `init_db` 中执行一次，避免每次连接都拿写锁校验 WAL；
    - 写路径可传 `immediate=True`（`isolation_level="IMMEDIATE"`），首次 DML 自动以
      `BEGIN IMMEDIATE` 拿写锁，消除多连接读升级写时的 `SQLITE_BUSY` 死锁；
    - `sqlite3.Connection.__exit__` 不自动 close，这里在 `finally` 显式关闭，避免阻塞 checkpoint。
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    iso = "IMMEDIATE" if immediate else ""
    conn = sqlite3.connect(str(db_path), isolation_level=iso)
    conn.row_factory = sqlite3.Row
    try:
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


_VALID_NOTE_DOMAINS = frozenset({"work", "daily", "creative", "shared"})
_INFERRED_COMMENT_RE = re.compile(r"<!--\s*fact_kind\s*:\s*inferred\s*-->", re.IGNORECASE)
_INFERRED_MARKER_RE = re.compile(r"(?:\[印象/待印证\]|\[待印证\]|fact_kind\s*:\s*inferred)", re.IGNORECASE)


def derive_note_domain(rel_path: str, title: str, fm: dict[str, Any] | None = None) -> str:
    """推导笔记所属领域（work / daily / creative / shared / ''）。

    优先读 frontmatter.domain，未显式标注时按路径与标题兜底：
    - STATE.md 或 FACT-02 / 日常 -> daily
    - FACT-03 / 创意 -> creative
    - FACT-01 / 工作 / Decisions / Projects -> work
    """
    meta = fm if isinstance(fm, dict) else {}
    raw_dom = str(meta.get("domain") or "").strip().lower()
    if raw_dom in _VALID_NOTE_DOMAINS:
        return raw_dom
    if raw_dom in {"personal", "life", "casual"}:
        return "daily"

    norm_path = str(rel_path or "").replace("\\", "/").strip()
    lower_path = norm_path.lower()
    stem = Path(norm_path).stem if norm_path else ""
    lower_stem = stem.lower()
    clean_title = str(title or "").strip()
    lower_title = clean_title.lower()
    note_type = str(meta.get("type") or "").strip().lower()

    if lower_stem == "state" or lower_path.endswith("/state.md") or note_type == "state":
        return "daily"
    if lower_stem == "cognition":
        return "shared"
    if "fact-02" in lower_stem or "fact-02" in lower_title:
        return "daily"
    if "fact-03" in lower_stem or "fact-03" in lower_title:
        return "creative"
    if "fact-01" in lower_stem or "fact-01" in lower_title:
        return "work"
    if (
        "/decisions/" in f"/{lower_path}"
        or "/projects/" in f"/{lower_path}"
        or note_type in {"decision", "project"}
        or lower_path.startswith(("10_working/hot.md", "10_working/handoff"))
    ):
        return "work"
    if "日常" in stem or "日常" in clean_title:
        return "daily"
    if "创意" in stem or "创意" in clean_title:
        return "creative"
    if "工作" in stem or "工作" in clean_title:
        return "work"
    return ""


def derive_note_fact_kind(fm: dict[str, Any] | None = None) -> str:
    """推导笔记级 fact_kind（observed | inferred）。"""
    meta = fm if isinstance(fm, dict) else {}
    raw_fk = str(meta.get("fact_kind") or "").strip().lower()
    return "inferred" if raw_fk == "inferred" else "observed"


def _extract_inferred_section_keys(raw_text: str, note_fact_kind: str) -> set[str]:
    """扫描原始 Markdown 中的三级小节，识别标记为 inferred 的小节 key。"""
    from agentbrain.parse import make_heading_section_key, normalize_section_key

    inferred_keys: set[str] = set()
    cur_heading = ""
    cur_lines: list[str] = []

    def _flush_sec() -> None:
        if not cur_heading:
            return
        sec_key: str | None = None
        checked_first = False
        for ln in cur_lines:
            s = ln.strip()
            if not checked_first and not s:
                continue
            if not checked_first:
                checked_first = True
                m_key = re.match(r"^<!--\s*section_key:\s*(.+?)\s*-->$", s)
                if m_key:
                    raw_k = m_key.group(1)
                    if "|" in raw_k and "inferred" in raw_k.lower():
                        raw_k = raw_k.split("|", 1)[0]
                    sec_key = normalize_section_key(raw_k)
                    continue
        resolved = sec_key if sec_key else make_heading_section_key(cur_heading)
        joined = "\n".join([cur_heading, *cur_lines])
        if (
            note_fact_kind == "inferred"
            or _INFERRED_COMMENT_RE.search(joined)
            or _INFERRED_MARKER_RE.search(joined)
        ):
            inferred_keys.add(resolved)

    for raw_line in str(raw_text or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("### "):
            _flush_sec()
            cur_heading = stripped[4:].strip()
            cur_lines = []
            continue
        if stripped.startswith(("# ", "## ")) or stripped == "<!-- agentbrain:managed:end -->":
            _flush_sec()
            cur_heading = ""
            cur_lines = []
            continue
        if cur_heading:
            cur_lines.append(raw_line)
    _flush_sec()
    return inferred_keys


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
        ("domain", "TEXT DEFAULT ''"),
        ("fact_kind", "TEXT DEFAULT 'observed'"),
    )
    added_cols: set[str] = set()
    for col_name, col_def in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE notes ADD COLUMN {col_name} {col_def}")
            added_cols.add(col_name)

    if "domain" in added_cols or "fact_kind" in added_cols:
        rows = conn.execute("SELECT id, path, title, type, fm_json FROM notes").fetchall()
        for r in rows:
            try:
                fm = json.loads(r["fm_json"] or "{}")
                if not isinstance(fm, dict):
                    fm = {}
            except (TypeError, json.JSONDecodeError):
                fm = {}
            if not fm.get("type") and r["type"]:
                fm = {**fm, "type": r["type"]}
            dom = derive_note_domain(str(r["path"] or ""), str(r["title"] or ""), fm)
            fk = derive_note_fact_kind(fm)
            conn.execute(
                "UPDATE notes SET domain = ?, fact_kind = ? WHERE id = ?",
                (dom, fk, int(r["id"])),
            )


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
            fact_kind TEXT NOT NULL DEFAULT 'observed',
            first_seen_us INTEGER NOT NULL DEFAULT 0,
            last_ref_us INTEGER NOT NULL DEFAULT 0,
            last_update_us INTEGER NOT NULL DEFAULT 0,
            archived_at_utc TEXT,
            UNIQUE(note_path, section_key)
        )
        """
    )
    sec_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(sections)").fetchall()
    }
    if "fact_kind" not in sec_cols:
        conn.execute("ALTER TABLE sections ADD COLUMN fact_kind TEXT NOT NULL DEFAULT 'observed'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sections_path ON sections(note_path)")


def _ensure_diary_tables(conn: sqlite3.Connection) -> None:
    """兼容旧库：原位补齐物理隔离的情景记忆表 `diary_entries` 与 `diary_fts`。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS diary_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT NOT NULL,
            ledger TEXT NOT NULL,
            entry_date TEXT NOT NULL,
            time_hm TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'daily',
            occurred_hint TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            text_hash TEXT NOT NULL,
            mtime REAL NOT NULL
        )
        """
    )
    diary_cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(diary_entries)").fetchall()
    }
    if "occurred_hint" not in diary_cols:
        conn.execute("ALTER TABLE diary_entries ADD COLUMN occurred_hint TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_diary_entries_rel_path ON diary_entries(rel_path)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_diary_entries_date_ledger ON diary_entries(entry_date, ledger)"
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS diary_fts USING fts5(
            entry_id UNINDEXED,
            segmented_text
        )
        """
    )


def _ensure_media_tables(conn: sqlite3.Connection) -> None:
    """兼容旧库：原位补齐物理隔离的精选多模态记忆表 `media_assets` 与 `media_fts`。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS media_assets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            media_id TEXT UNIQUE NOT NULL,
            card_rel_path TEXT UNIQUE NOT NULL,
            asset_rel_path TEXT NOT NULL,
            media_type TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            duration_sec REAL,
            created TEXT NOT NULL,
            source_client TEXT NOT NULL DEFAULT '',
            private INTEGER NOT NULL DEFAULT 0,
            title TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            related_json TEXT NOT NULL DEFAULT '[]',
            reason TEXT NOT NULL DEFAULT '',
            visual_summary TEXT NOT NULL DEFAULT '',
            mtime REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_assets_sha256 ON media_assets(sha256)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_assets_created ON media_assets(created)")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS media_fts USING fts5(
            media_row_id UNINDEXED,
            segmented_text
        )
        """
    )


def init_db(config: AppConfig) -> Path:
    """初始化运行时目录与数据库表结构（仅此处执行一次 WAL 切换）。"""
    config.broker.ensure_runtime_dirs()
    db_path = config.broker.db_path
    with connect_db(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.executescript(SCHEMA_SQL)
        _ensure_notes_columns(conn)
        _ensure_chunks_columns(conn)
        _ensure_diary_tables(conn)
        _ensure_media_tables(conn)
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
NEVER_INDEX_DIRS = ("30_Diary", "40_Media", "40_Sessions", "50_Inbox/new", "90_Archive")
# 单文件级排除：BOX.md 是与他交换东西的盒子，含「保险柜」私密段，整篇不进索引、不进检索。
NEVER_INDEX_FILES = ("20_LongTerm/Entities/BOX.md",)
_NEVER_INDEX_DIRS_LOWER = tuple(d.lower() for d in NEVER_INDEX_DIRS)
_NEVER_INDEX_FILES_LOWER = frozenset(f.lower() for f in NEVER_INDEX_FILES)


def _iter_profile_markdowns(profile_dir: Path) -> list[Path]:
    """扫描 profile 目录下的所有 Markdown 笔记（跳过隐藏/状态目录、符号链接与禁索引目录，Windows 大小写无关）。"""
    if not profile_dir.exists() or profile_dir.is_symlink():
        return []
    files: list[Path] = []
    for p in sorted(profile_dir.rglob("*.md")):
        if p.is_symlink():
            continue
        rel_parts = p.relative_to(profile_dir).parts
        # 跳过 .state 等以点号开头的内部目录
        if any(part.startswith(".") for part in rel_parts):
            continue
        rel_lower = "/".join(rel_parts).lower()
        if any(rel_lower == d or rel_lower.startswith(d + "/") for d in _NEVER_INDEX_DIRS_LOWER):
            continue
        if rel_lower in _NEVER_INDEX_FILES_LOWER:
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
            "UPDATE links SET dst_id = ? WHERE id = ? AND dst_id IS NOT ?",
            (dst_id, int(lrow["id"]), dst_id),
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


def reindex_diary_file(
    conn: sqlite3.Connection,
    config: AppConfig,
    file_path: Path,
    ledger: str,
) -> int:
    """将单篇日记文件增量同步到物理隔离表 `diary_entries` 与 `diary_fts`（绝不碰 notes/chunks/rev）。"""
    _ensure_diary_tables(conn)
    profile_dir = config.profile_dir
    try:
        rel_path = file_path.relative_to(profile_dir).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()

    old_ids = [
        int(r["id"])
        for r in conn.execute(
            "SELECT id FROM diary_entries WHERE rel_path = ?",
            (rel_path,),
        ).fetchall()
    ]
    if old_ids:
        placeholders = ",".join("?" for _ in old_ids)
        conn.execute(f"DELETE FROM diary_fts WHERE entry_id IN ({placeholders})", old_ids)
        conn.execute("DELETE FROM diary_entries WHERE rel_path = ?", (rel_path,))

    if not file_path.exists() or not file_path.is_file() or file_path.is_symlink():
        return 0

    try:
        mtime = float(file_path.stat().st_mtime)
    except OSError:
        return 0

    clean_ledger = str(ledger or "").strip().lower() or "public"
    entries = parse_diary_file_entries(file_path, clean_ledger)
    written = 0
    for entry in entries:
        occ_hint = str(entry.get("occurred_hint") or "")
        cur = conn.execute(
            """
            INSERT INTO diary_entries (
                rel_path, ledger, entry_date, time_hm, author, kind, occurred_hint, content, text_hash, mtime
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel_path,
                clean_ledger,
                entry["entry_date"],
                entry["time_hm"],
                entry["author"],
                entry["kind"],
                occ_hint,
                entry["content"],
                entry["text_hash"],
                mtime,
            ),
        )
        entry_id = int(cur.lastrowid)
        fts_source = f"{occ_hint} {entry['content']}".strip() if occ_hint else entry["content"]
        seg_text = segment_for_index(fts_source)
        conn.execute(
            "INSERT INTO diary_fts (entry_id, segmented_text) VALUES (?, ?)",
            (entry_id, seg_text),
        )
        written += 1
    return written


def sync_diary_index(conn: sqlite3.Connection, config: AppConfig) -> dict[str, int]:
    """按 mtime 增量同步 `30_Diary/` 到独立情景表（绝不写 notes/chunks/links，绝不改 rev）。"""
    _ensure_diary_tables(conn)
    profile_dir = config.profile_dir
    existing_rows = conn.execute(
        "SELECT rel_path, MAX(mtime) AS max_mtime FROM diary_entries GROUP BY rel_path"
    ).fetchall()
    existing_mtimes: dict[str, float] = {
        str(r["rel_path"]): float(r["max_mtime"]) for r in existing_rows
    }

    seen_paths: set[str] = set()
    updated_files = 0
    skipped_files = 0
    deleted_files = 0
    written_entries = 0

    for ledger in ("public", "private", "lifelog"):
        for file_path in iter_diary_files(config, ledger):
            if file_path.is_symlink():
                continue
            rel_path = file_path.relative_to(profile_dir).as_posix()
            seen_paths.add(rel_path)
            try:
                mtime = float(file_path.stat().st_mtime)
            except OSError:
                continue
            prev_mtime = existing_mtimes.get(rel_path)
            if prev_mtime is not None and abs(prev_mtime - mtime) < 1e-6:
                skipped_files += 1
                continue
            written_entries += reindex_diary_file(conn, config, file_path, ledger)
            updated_files += 1

    for old_rel in existing_mtimes:
        if old_rel not in seen_paths:
            old_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM diary_entries WHERE rel_path = ?",
                    (old_rel,),
                ).fetchall()
            ]
            if old_ids:
                placeholders = ",".join("?" for _ in old_ids)
                conn.execute(f"DELETE FROM diary_fts WHERE entry_id IN ({placeholders})", old_ids)
            conn.execute("DELETE FROM diary_entries WHERE rel_path = ?", (old_rel,))
            deleted_files += 1

    return {
        "updated_files": updated_files,
        "skipped_files": skipped_files,
        "deleted_files": deleted_files,
        "written_entries": written_entries,
    }


def reindex_diary_only(
    config: AppConfig,
    file_path: Path | str | None = None,
) -> dict[str, int]:
    """独立增量更新日记情景索引（供 `diary_append` 调用，不扫描主库、不递增 rev）。"""
    db_path = init_db(config)
    with connect_db(db_path, immediate=True) as conn:
        if file_path is None:
            stats = sync_diary_index(conn, config)
            conn.commit()
            return stats
        target = Path(file_path)
        norm = target.as_posix().lower()
        if "/lifelog/" in norm:
            ledger = "lifelog"
        elif "/private/" in norm:
            ledger = "private"
        else:
            ledger = "public"
        written = reindex_diary_file(conn, config, target, ledger)
        conn.commit()
        return {
            "updated_files": 1 if target.exists() else 0,
            "skipped_files": 0,
            "deleted_files": 0 if target.exists() else 1,
            "written_entries": written,
        }


def sync_media_index(conn: sqlite3.Connection, config: AppConfig) -> int:
    """将 40_Media/ 下的精选多模态记忆卡片增量同步至物理隔离的 media_assets + media_fts 表。"""
    _ensure_media_tables(conn)
    profile_dir = config.profile_dir
    root_dir_name = config.memory.media.root_dir
    card_paths = iter_media_cards(profile_dir, root_dir_name)

    existing_rows = conn.execute(
        "SELECT id, card_rel_path, mtime FROM media_assets"
    ).fetchall()
    existing_by_path: dict[str, sqlite3.Row] = {str(r["card_rel_path"]): r for r in existing_rows}
    seen_paths: set[str] = set()
    changed = 0

    for card_path in card_paths:
        rel_path = card_path.relative_to(profile_dir).as_posix()
        try:
            mtime = float(card_path.stat().st_mtime)
        except OSError:
            continue
        prev = existing_by_path.get(rel_path)
        if prev is not None and abs(float(prev["mtime"]) - mtime) < 1e-6:
            # 确认对应资产文件仍存在
            card_check = parse_media_card(card_path, profile_dir)
            if card_check is not None:
                seen_paths.add(rel_path)
                continue

        card = parse_media_card(card_path, profile_dir)
        if card is None:
            continue
        seen_paths.add(rel_path)

        if prev is not None:
            prev_id = int(prev["id"])
            conn.execute("DELETE FROM media_fts WHERE media_row_id = ?", (prev_id,))
            conn.execute("DELETE FROM media_assets WHERE id = ?", (prev_id,))

        cur = conn.execute(
            """
            INSERT OR REPLACE INTO media_assets (
                media_id, card_rel_path, asset_rel_path, media_type, sha256,
                size_bytes, duration_sec, created, source_client, private,
                title, tags_json, related_json, reason, visual_summary, mtime
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                card.media_id,
                card.card_rel_path,
                card.asset_rel_path,
                card.media_type,
                card.sha256,
                card.size_bytes,
                card.duration_sec,
                card.created,
                card.source_client,
                1 if card.private else 0,
                card.title,
                json.dumps(list(card.tags), ensure_ascii=False),
                json.dumps(list(card.related), ensure_ascii=False),
                card.reason,
                card.visual_summary,
                mtime,
            ),
        )
        row_id = int(cur.lastrowid)
        searchable = " ".join(
            part
            for part in (
                card.title,
                card.reason,
                card.visual_summary,
                " ".join(card.tags),
                " ".join(card.related),
            )
            if part
        )
        seg_text = segment_for_index(searchable)
        conn.execute(
            "INSERT INTO media_fts (media_row_id, segmented_text) VALUES (?, ?)",
            (row_id, seg_text),
        )
        changed += 1

    for old_path, old_row in existing_by_path.items():
        if old_path not in seen_paths:
            old_id = int(old_row["id"])
            conn.execute("DELETE FROM media_fts WHERE media_row_id = ?", (old_id,))
            conn.execute("DELETE FROM media_assets WHERE id = ?", (old_id,))
            changed += 1

    return changed


def reindex_media_only(config: AppConfig) -> int:
    """仅增量刷新 media_assets + media_fts（写入或删除精选媒体后极速调用）。"""
    db_path = init_db(config)
    with connect_db(db_path, immediate=True) as conn:
        changed = sync_media_index(conn, config)
        conn.commit()
    return changed


def reindex(config: AppConfig) -> ReindexStats:
    """对当前 profile 执行增量索引，清理已删除笔记并执行事实键收敛。"""
    db_path = init_db(config)
    profile_dir = config.profile_dir
    md_files = _iter_profile_markdowns(profile_dir)

    added = 0
    updated = 0
    skipped = 0
    deleted = 0

    with connect_db(db_path, immediate=True) as conn:
        _ensure_notes_columns(conn)
        _ensure_chunks_columns(conn)
        _ensure_diary_tables(conn)
        _ensure_media_tables(conn)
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
            note_domain = derive_note_domain(rel_path, parsed.title, fm)
            note_fact_kind = derive_note_fact_kind(fm)
            inferred_sec_keys = _extract_inferred_section_keys(raw_text, note_fact_kind)
            fm_json = json.dumps(fm, ensure_ascii=False)

            if prev is None:
                cur = conn.execute(
                    """
                    INSERT INTO notes (
                        path, title, type, tags, status, category, confidence,
                        fact_key, valid_from, valid_to, episode,
                        created, updated, last_activated, access_count, pinned, source,
                        keys_json, keys2_json, trigger_order, domain, fact_kind,
                        fm_json, mtime, hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                        note_domain,
                        note_fact_kind,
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
                        domain = ?, fact_kind = ?,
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
                        note_domain,
                        note_fact_kind,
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
                seg = segment_for_index(sanitize_for_index(chunk_text))
                sec_key, sec_heading = (
                    parsed.chunk_sections[idx]
                    if idx < len(parsed.chunk_sections)
                    else ("", "")
                )
                conn.execute(
                    "INSERT INTO chunks (note_id, idx, text, seg, section_key, section_heading) VALUES (?, ?, ?, ?, ?, ?)",
                    (note_id, idx, chunk_text, seg, sec_key, sec_heading),
                )

            # 维护 sections 表：新行写入 first_seen_us；已有行只更新 heading 与 fact_kind，绝不清零引用/更新时间戳
            active_section_keys: set[str] = set()
            for sec in parsed.sections:
                active_section_keys.add(sec.key)
                sec_fk = "inferred" if sec.key in inferred_sec_keys else note_fact_kind
                conn.execute(
                    """
                    INSERT INTO sections (
                        note_path, section_key, heading, fact_kind,
                        first_seen_us, last_ref_us, last_update_us, archived_at_utc
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, NULL)
                    ON CONFLICT(note_path, section_key) DO UPDATE SET
                        heading = excluded.heading,
                        fact_kind = excluded.fact_kind
                    """,
                    (rel_path, sec.key, sec.heading, sec_fk, reindex_now_us),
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
            sync_diary_index(conn, config)
            sync_media_index(conn, config)
            converged = 0
            conn.commit()
            total_notes = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
            total_chunks = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
            total_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
            new_rev = current_rev
        else:
            _resolve_link_targets(conn)
            converged = _converge_fact_keys(conn)
            sync_diary_index(conn, config)
            sync_media_index(conn, config)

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
        with connect_db(db_path, immediate=True) as conn:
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
        with connect_db(db_path, immediate=True) as conn:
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


def check_db_integrity(db_path: Path) -> bool:
    """执行 PRAGMA quick_check 检查 SQLite 索引库完整性；正常返回 True，缺失/损坏/异常返回 False。"""
    p = Path(db_path)
    if not p.exists() or not p.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(p))
        rows = conn.execute("PRAGMA quick_check").fetchall()
        return len(rows) == 1 and str(rows[0][0]).strip().lower() == "ok"
    except (sqlite3.DatabaseError, sqlite3.OperationalError, OSError):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def ensure_healthy_index(config: AppConfig) -> dict[str, Any]:
    """启动自愈检查：若索引库存在但损坏，备份为 .corrupt.<timestamp> 并从 Vault 无损重建。"""
    db_path = config.broker.db_path
    if not db_path.exists():
        return {
            "checked": False,
            "healthy": True,
            "rebuilt": False,
            "backup_path": None,
        }
    if check_db_integrity(db_path):
        return {
            "checked": True,
            "healthy": True,
            "rebuilt": False,
            "backup_path": None,
        }

    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    backup_path = db_path.with_name(f"{db_path.name}.corrupt.{ts}")
    seq = 1
    while backup_path.exists():
        backup_path = db_path.with_name(f"{db_path.name}.corrupt.{ts}-{seq}")
        seq += 1

    _replace_with_retry(db_path, backup_path)
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(f"{db_path.name}{suffix}")
        if sidecar.exists():
            try:
                _unlink_with_retry(sidecar)
            except OSError:
                pass

    stats = reindex(config)
    _logger.warning(
        "Corrupt index DB backed up to %s and rebuilt (%d notes)",
        backup_path,
        stats.total_notes,
    )
    return {
        "checked": True,
        "healthy": False,
        "rebuilt": True,
        "backup_path": str(backup_path),
        "total_notes": stats.total_notes,
    }


def delete_notes_from_index(config: AppConfig, rel_paths: Iterable[str]) -> int:
    """从索引库删除指定路径的 notes / chunks / links / sections 行。"""
    clean_paths = sorted({str(p).replace("\\", "/").strip() for p in rel_paths if str(p).strip()})
    if not clean_paths:
        return 0
    db_path = config.broker.db_path
    if not db_path.exists():
        return 0
    removed = 0
    with connect_db(db_path, immediate=True) as conn:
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
