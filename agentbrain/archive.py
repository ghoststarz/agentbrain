"""14 天遗忘与自动归档模块（仅由夜间复盘按配置触发）。"""

from __future__ import annotations

import datetime as dt
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agentbrain.atomic import atomic_write_text
from agentbrain.config import AppConfig
from agentbrain.index import _ensure_notes_columns, connect_db, delete_notes_from_index, reindex
from agentbrain.parse import make_heading_section_key, split_frontmatter

if TYPE_CHECKING:
    from agentbrain.proactive import ProactiveStore

ARCHIVE_VERSION = 1
SECTION_ARCHIVE_VERSION = 2
_SCAN_ROOTS = ("10_Working", "20_LongTerm")
# 排除 STATE*.md 与 BOX*.md（如 20_LongTerm/Entities/STATE.md、BOX.md）：
# state 页是日常刷新状态页，BOX.md 是收发件与保险柜盒子，均永不归档；
# 不按整个 Entities 目录排除，以免影响其他长期未访问实体页的正常归档。
_NEVER_ARCHIVE_NAME_PREFIXES = ("STATE", "BOX")


def _is_never_archive(file_path: Path) -> bool:
    if file_path.suffix.lower() != ".md":
        return False
    stem_upper = file_path.stem.upper()
    return any(stem_upper.startswith(prefix) for prefix in _NEVER_ARCHIVE_NAME_PREFIXES)


@dataclass(frozen=True)
class ArchiveCandidate:
    """满足遗忘条件的单条归档候选。"""

    rel_path: str
    src_path: Path
    mtime_us: int
    last_access_us: int
    effective_last_us: int
    dest_rel_path: str | None = None
    reason: str = "stale"


@dataclass(frozen=True)
class ArchiveRecord:
    """已落盘归档记录。"""

    note_path: str
    archived_path: str
    mtime_us: int
    last_access_us: int
    archived_at_utc: str
    archive_version: int = ARCHIVE_VERSION


def _load_access_map(config: AppConfig) -> dict[str, int]:
    """从索引库读取所有笔记的 last_access_us。"""
    db_path = config.broker.db_path
    if not db_path.exists():
        return {}
    try:
        with connect_db(db_path) as conn:
            _ensure_notes_columns(conn)
            rows = conn.execute("SELECT path, last_access_us FROM notes").fetchall()
            return {str(r["path"]): int(r["last_access_us"] or 0) for r in rows}
    except Exception:
        return {}


def _parse_iso_to_us(raw: object) -> int | None:
    """将 frontmatter 中的日期或 ISO 时间戳转为 UTC 微秒时间戳。"""
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        val = raw if raw.tzinfo is not None else raw.replace(tzinfo=dt.timezone.utc)
        return int(val.astimezone(dt.timezone.utc).timestamp() * 1_000_000)
    if isinstance(raw, dt.date):
        val = dt.datetime(raw.year, raw.month, raw.day, tzinfo=dt.timezone.utc)
        return int(val.timestamp() * 1_000_000)
    text = str(raw).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            d = dt.date.fromisoformat(text)
            return int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1_000_000)
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(parsed.astimezone(dt.timezone.utc).timestamp() * 1_000_000)
    except ValueError:
        return None


def _has_superseded_by(fm: dict[str, object]) -> bool:
    val = fm.get("superseded_by")
    if val is None:
        return False
    if isinstance(val, list):
        return any(str(x).strip() for x in val)
    return bool(str(val).strip())


def plan_archive(
    config: AppConfig,
    now_us: int,
    *,
    days: int = 14,
    superseded_archive_days: int = 30,
) -> list[ArchiveCandidate]:
    """扫描 10_Working/ 与 20_LongTerm/ 下所有文件，筛选归档候选。

    包含两类候选（均受豁免名单控制）：
    1. 超过 ``days`` 天未改且未访问的常规文件；
    2. ``20_LongTerm/Decisions/`` 下已被 ``superseded_by`` 取代超过
       ``superseded_archive_days`` 天的旧 ADR（目标路径为 ``90_Archive/Decisions/``）。
    """
    profile_dir = config.profile_dir
    if not profile_dir.exists():
        return []

    access_map = _load_access_map(config)
    threshold_us = int(now_us) - max(1, int(days)) * 86_400 * 1_000_000
    superseded_threshold_us = (
        int(now_us) - int(superseded_archive_days) * 86_400 * 1_000_000
        if int(superseded_archive_days) > 0
        else None
    )
    decisions_dir = profile_dir / "20_LongTerm" / "Decisions"
    candidates_by_rel: dict[str, ArchiveCandidate] = {}

    for sub in _SCAN_ROOTS:
        root = profile_dir / sub
        if not root.exists() or root.is_symlink():
            continue
        for file_path in sorted(root.rglob("*")):
            if file_path.is_symlink() or not file_path.is_file():
                continue
            if _is_never_archive(file_path):
                continue
            rel_path = file_path.relative_to(profile_dir).as_posix()
            try:
                mtime_us = int(file_path.stat().st_mtime * 1_000_000)
            except OSError:
                continue
            last_access_us = int(access_map.get(rel_path, 0))
            effective_last_us = max(mtime_us, last_access_us)

            # L-1: 20_LongTerm/Decisions/ 下已被 superseded_by 取代超过阈值的旧 ADR
            is_superseded_adr = False
            if (
                superseded_threshold_us is not None
                and file_path.suffix.lower() == ".md"
                and rel_path.startswith("20_LongTerm/Decisions/")
            ):
                try:
                    raw_text = file_path.read_text(encoding="utf-8", errors="replace")
                    fm, _ = split_frontmatter(raw_text)
                except Exception:  # noqa: BLE001
                    fm = {}
                if _has_superseded_by(fm):
                    superseded_ts_us = mtime_us
                    for date_key in ("superseded_at", "valid_to"):
                        parsed_us = _parse_iso_to_us(fm.get(date_key))
                        if parsed_us is not None:
                            superseded_ts_us = min(superseded_ts_us, parsed_us)
                    if superseded_ts_us < superseded_threshold_us:
                        rel_inside = file_path.relative_to(decisions_dir).as_posix()
                        candidates_by_rel[rel_path] = ArchiveCandidate(
                            rel_path=rel_path,
                            src_path=file_path,
                            mtime_us=mtime_us,
                            last_access_us=last_access_us,
                            effective_last_us=superseded_ts_us,
                            dest_rel_path=f"90_Archive/Decisions/{rel_inside}",
                            reason="superseded_adr",
                        )
                        is_superseded_adr = True

            if not is_superseded_adr and effective_last_us < threshold_us:
                candidates_by_rel[rel_path] = ArchiveCandidate(
                    rel_path=rel_path,
                    src_path=file_path,
                    mtime_us=mtime_us,
                    last_access_us=last_access_us,
                    effective_last_us=effective_last_us,
                )

    candidates = list(candidates_by_rel.values())
    candidates.sort(key=lambda c: c.rel_path)
    return candidates


def _resolve_non_clobber_dest(dest: Path, ts_suffix: str) -> Path:
    if not dest.exists():
        return dest
    candidate = dest.with_name(f"{dest.stem}-{ts_suffix}{dest.suffix}")
    seq = 1
    while candidate.exists():
        candidate = dest.with_name(f"{dest.stem}-{ts_suffix}-{seq}{dest.suffix}")
        seq += 1
    return candidate


def apply_archive(
    config: AppConfig,
    plan: list[ArchiveCandidate],
    *,
    store: ProactiveStore | None = None,
    now_utc: dt.datetime | None = None,
) -> list[ArchiveRecord]:
    """将候选文件整文件移至 90_Archive/（不覆盖），写审计并清理索引。"""
    if not plan:
        return []

    ts_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=dt.timezone.utc)
    else:
        ts_utc = ts_utc.astimezone(dt.timezone.utc)
    archived_at_utc = ts_utc.isoformat()
    ts_suffix = ts_utc.strftime("%Y%m%d%H%M%S")

    eff_store = store
    if eff_store is None:
        from agentbrain.proactive import ProactiveStore as _Store

        eff_store = _Store.from_app_config(config)

    config.broker.ensure_runtime_dirs()
    audit_file = config.broker.audit_dir / "archive.jsonl"

    records: list[ArchiveRecord] = []
    moved_paths: list[str] = []

    for cand in plan:
        if not cand.src_path.exists() or cand.src_path.is_symlink():
            continue
        if cand.dest_rel_path:
            raw_dest = config.profile_dir / Path(cand.dest_rel_path)
        else:
            raw_dest = config.profile_dir / "90_Archive" / Path(cand.rel_path)
        dest = _resolve_non_clobber_dest(raw_dest, ts_suffix)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cand.src_path), str(dest))
        archived_rel = dest.relative_to(config.profile_dir).as_posix()

        eff_store.record_archive_log(
            note_path=cand.rel_path,
            archived_path=archived_rel,
            mtime_us=cand.mtime_us,
            last_access_us=cand.last_access_us,
            archived_at_utc=archived_at_utc,
            archive_version=ARCHIVE_VERSION,
        )
        rec = ArchiveRecord(
            note_path=cand.rel_path,
            archived_path=archived_rel,
            mtime_us=cand.mtime_us,
            last_access_us=cand.last_access_us,
            archived_at_utc=archived_at_utc,
            archive_version=ARCHIVE_VERSION,
        )
        with audit_file.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "note_path": rec.note_path,
                        "archived_path": rec.archived_path,
                        "mtime_us": rec.mtime_us,
                        "last_access_us": rec.last_access_us,
                        "archived_at_utc": rec.archived_at_utc,
                        "archive_version": rec.archive_version,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        records.append(rec)
        moved_paths.append(cand.rel_path)

    if moved_paths:
        delete_notes_from_index(config, moved_paths)

    return records


@dataclass(frozen=True)
class SectionArchiveCandidate:
    """满足小节级归档条件的单个 ### 小节候选。"""

    note_path: str
    section_key: str
    heading: str
    first_seen_us: int
    last_ref_us: int
    last_update_us: int
    effective_last_us: int


@dataclass(frozen=True)
class SectionArchiveRecord:
    """小节归档执行结果记录（含 dry-run 与单页失败状态）。"""

    note_path: str
    section_key: str
    heading: str
    archived_path: str
    first_seen_us: int
    last_ref_us: int
    last_update_us: int
    effective_last_us: int
    archived_at_utc: str
    moved: bool
    error: str | None = None
    archive_version: int = SECTION_ARCHIVE_VERSION


def _section_archive_rel_path(note_path: str) -> str:
    clean = str(note_path).replace("\\", "/").strip()
    base = clean[:-3] if clean.lower().endswith(".md") else clean
    return f"90_Archive/{base}-已退役小节.md"


def _format_utc_date(ts_us: int) -> str:
    if int(ts_us) <= 0:
        return "从未"
    return dt.datetime.fromtimestamp(int(ts_us) / 1_000_000, tz=dt.timezone.utc).strftime("%Y-%m-%d")


def _resolved_managed_section_key(sec: object) -> str:
    sec_key = getattr(sec, "section_key", None)
    if sec_key:
        return str(sec_key)
    return make_heading_section_key(str(getattr(sec, "heading", "")))


def plan_section_archive(
    config: AppConfig,
    now_us: int,
    *,
    days: int | None = None,
) -> list[SectionArchiveCandidate]:
    """只读筛选超过 days 天未被引用/更新的 ### 小节候选（仅受管块且至少保留多节页面）。"""
    db_path = config.broker.db_path
    if not db_path.exists():
        return []

    eff_days = max(
        1,
        int(days if days is not None else config.memory.proactive.section_archive_after_days),
    )
    scope_prefix = (
        str(config.memory.proactive.section_archive_scope_prefix or "20_LongTerm/Facts/")
        .replace("\\", "/")
        .strip()
        or "20_LongTerm/Facts/"
    )
    threshold_us = int(now_us) - eff_days * 86_400 * 1_000_000

    with connect_db(db_path) as conn:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sections'"
        ).fetchone()
        if tbl is None:
            return []
        rows = conn.execute(
            """
            SELECT note_path, section_key, heading, first_seen_us, last_ref_us, last_update_us
            FROM sections
            WHERE archived_at_utc IS NULL
            """
        ).fetchall()

    by_path: dict[str, list[SectionArchiveCandidate]] = {}
    for row in rows:
        note_path = str(row["note_path"] or "").replace("\\", "/").strip()
        if not note_path.startswith(scope_prefix):
            continue
        file_path = config.profile_dir / Path(note_path)
        if _is_never_archive(file_path):
            continue
        # 日常与创意页豁免 14 天未引用自动归档（只对工作类小节止胀）
        stem = file_path.stem
        if "日常" in stem or "创意" in stem:
            continue
        first_seen_us = int(row["first_seen_us"] or 0)
        last_ref_us = int(row["last_ref_us"] or 0)
        last_update_us = int(row["last_update_us"] or 0)
        effective_last_us = max(last_ref_us, last_update_us, first_seen_us)
        if effective_last_us >= threshold_us:
            continue
        by_path.setdefault(note_path, []).append(
            SectionArchiveCandidate(
                note_path=note_path,
                section_key=str(row["section_key"] or ""),
                heading=str(row["heading"] or ""),
                first_seen_us=first_seen_us,
                last_ref_us=last_ref_us,
                last_update_us=last_update_us,
                effective_last_us=effective_last_us,
            )
        )

    if not by_path:
        return []

    from agentbrain.proactive_apply import (
        _extract_managed_block,
        _parse_managed_sections,
    )

    candidates: list[SectionArchiveCandidate] = []
    for note_path in sorted(by_path.keys()):
        file_path = config.profile_dir / Path(note_path)
        if not file_path.exists() or file_path.is_symlink() or not file_path.is_file():
            continue
        try:
            raw_text = file_path.read_text(encoding="utf-8")
        except OSError:
            continue
        managed_block = _extract_managed_block(raw_text)
        if not managed_block:
            continue
        _preamble, managed_sections, _links = _parse_managed_sections(managed_block)
        if len(managed_sections) < 2:
            continue
        sec_by_key = {_resolved_managed_section_key(sec): sec for sec in managed_sections}
        for cand in sorted(by_path[note_path], key=lambda c: c.section_key):
            sec = sec_by_key.get(cand.section_key)
            if sec is None:
                continue
            if not str(sec.body or "").strip():
                continue
            candidates.append(cand)

    candidates.sort(key=lambda c: (c.note_path, c.section_key))
    return candidates


def apply_section_archive(
    config: AppConfig,
    plan: list[SectionArchiveCandidate],
    *,
    store: ProactiveStore | None = None,
    now_utc: dt.datetime | None = None,
    dry_run: bool = True,
) -> list[SectionArchiveRecord]:
    """将过期 ### 小节整节迁移到 90_Archive/<相对路径去 .md>-已退役小节.md；dry_run=True 绝不落盘。"""
    if not plan:
        return []

    ts_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    if ts_utc.tzinfo is None:
        ts_utc = ts_utc.replace(tzinfo=dt.timezone.utc)
    else:
        ts_utc = ts_utc.astimezone(dt.timezone.utc)
    archived_at_utc = ts_utc.isoformat()
    archived_date_str = ts_utc.strftime("%Y-%m-%d")

    if dry_run:
        return [
            SectionArchiveRecord(
                note_path=cand.note_path,
                section_key=cand.section_key,
                heading=cand.heading,
                archived_path=_section_archive_rel_path(cand.note_path),
                first_seen_us=cand.first_seen_us,
                last_ref_us=cand.last_ref_us,
                last_update_us=cand.last_update_us,
                effective_last_us=cand.effective_last_us,
                archived_at_utc=archived_at_utc,
                moved=False,
                archive_version=SECTION_ARCHIVE_VERSION,
            )
            for cand in plan
        ]

    from agentbrain.proactive_apply import (
        _extract_managed_block,
        _merge_managed_block,
        _parse_frontmatter_and_body,
        _parse_managed_sections,
        _render_managed_sections,
    )

    eff_store = store
    if eff_store is None:
        from agentbrain.proactive import ProactiveStore as _Store

        eff_store = _Store.from_app_config(config)

    config.broker.ensure_runtime_dirs()
    audit_file = config.broker.audit_dir / "archive.jsonl"

    by_path: dict[str, list[SectionArchiveCandidate]] = {}
    for cand in plan:
        by_path.setdefault(cand.note_path, []).append(cand)

    records: list[SectionArchiveRecord] = []
    any_moved = False

    for note_path in sorted(by_path.keys()):
        page_cands = by_path[note_path]
        archived_rel = _section_archive_rel_path(note_path)
        src_path = config.profile_dir / Path(note_path)
        try:
            if not src_path.exists() or src_path.is_symlink() or not src_path.is_file():
                raise FileNotFoundError(f"source page missing: {note_path}")
            mtime_us = int(src_path.stat().st_mtime * 1_000_000)
            raw_text = src_path.read_text(encoding="utf-8")
            fm, _body = _parse_frontmatter_and_body(raw_text)
            managed_block = _extract_managed_block(raw_text)
            if not managed_block:
                raise ValueError(f"managed block missing: {note_path}")
            preamble, managed_sections, link_lines = _parse_managed_sections(managed_block)

            target_by_key = {c.section_key: c for c in page_cands}
            remaining_sections = []
            removed_pairs: list[tuple[SectionArchiveCandidate, object]] = []
            for sec in managed_sections:
                rkey = _resolved_managed_section_key(sec)
                if rkey in target_by_key:
                    removed_pairs.append((target_by_key[rkey], sec))
                else:
                    remaining_sections.append(sec)

            if not removed_pairs:
                for cand in page_cands:
                    records.append(
                        SectionArchiveRecord(
                            note_path=cand.note_path,
                            section_key=cand.section_key,
                            heading=cand.heading,
                            archived_path=archived_rel,
                            first_seen_us=cand.first_seen_us,
                            last_ref_us=cand.last_ref_us,
                            last_update_us=cand.last_update_us,
                            effective_last_us=cand.effective_last_us,
                            archived_at_utc=archived_at_utc,
                            moved=False,
                            error="section_not_found_in_managed_block",
                            archive_version=SECTION_ARCHIVE_VERSION,
                        )
                    )
                continue

            rendered_managed = _render_managed_sections(preamble, remaining_sections, link_lines)
            updated_page = _merge_managed_block(
                raw_text,
                default_header="",
                managed_body=rendered_managed,
            )
            atomic_write_text(src_path, updated_page)

            dest_path = config.profile_dir / Path(archived_rel)
            page_title = str(fm.get("title") or "").strip() or src_path.stem
            if dest_path.exists():
                existing_arch = dest_path.read_text(encoding="utf-8").replace("\r\n", "\n").rstrip()
            else:
                existing_arch = f"# {page_title} · 已退役小节"

            appended_blocks: list[str] = []
            for cand, sec in removed_pairs:
                sec_heading = str(getattr(sec, "heading", "") or cand.heading).strip()
                sec_body = str(getattr(sec, "body", "") or "").replace("\r\n", "\n").strip()
                last_ref_str = _format_utc_date(cand.last_ref_us)
                block = (
                    f"### {sec_heading}\n"
                    f"> 已归档（{archived_date_str}）：上次引用 {last_ref_str}\n\n"
                    f"{sec_body}"
                )
                appended_blocks.append(block)

            new_arch_text = existing_arch + "\n\n" + "\n\n".join(appended_blocks) + "\n"
            atomic_write_text(dest_path, new_arch_text)

            for cand, sec in removed_pairs:
                sec_heading = str(getattr(sec, "heading", "") or cand.heading).strip()
                eff_store.record_archive_log(
                    note_path=cand.note_path,
                    archived_path=archived_rel,
                    mtime_us=mtime_us,
                    last_access_us=cand.last_ref_us,
                    archived_at_utc=archived_at_utc,
                    archive_version=SECTION_ARCHIVE_VERSION,
                    kind="section",
                )
                with audit_file.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(
                        json.dumps(
                            {
                                "kind": "section",
                                "note_path": cand.note_path,
                                "archived_path": archived_rel,
                                "section_key": cand.section_key,
                                "heading": sec_heading,
                                "effective_last_us": cand.effective_last_us,
                                "archived_at_utc": archived_at_utc,
                                "archive_version": SECTION_ARCHIVE_VERSION,
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                records.append(
                    SectionArchiveRecord(
                        note_path=cand.note_path,
                        section_key=cand.section_key,
                        heading=sec_heading,
                        archived_path=archived_rel,
                        first_seen_us=cand.first_seen_us,
                        last_ref_us=cand.last_ref_us,
                        last_update_us=cand.last_update_us,
                        effective_last_us=cand.effective_last_us,
                        archived_at_utc=archived_at_utc,
                        moved=True,
                        archive_version=SECTION_ARCHIVE_VERSION,
                    )
                )
                any_moved = True
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            for cand in page_cands:
                records.append(
                    SectionArchiveRecord(
                        note_path=cand.note_path,
                        section_key=cand.section_key,
                        heading=cand.heading,
                        archived_path=archived_rel,
                        first_seen_us=cand.first_seen_us,
                        last_ref_us=cand.last_ref_us,
                        last_update_us=cand.last_update_us,
                        effective_last_us=cand.effective_last_us,
                        archived_at_utc=archived_at_utc,
                        moved=False,
                        error=err_msg,
                        archive_version=SECTION_ARCHIVE_VERSION,
                    )
                )

    if any_moved:
        reindex(config)

    return records
