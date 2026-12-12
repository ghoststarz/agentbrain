"""日常轨迹暗渠（LifeLog）：当 STATE.md 或日常/创意小节被覆盖替换时，
只把「真正被删改 + 日记里没提过」的日常切片无损沉入 `30_Diary/LifeLog/YYYY/MM.md`，
并同步进情景记忆表 `diary_entries`（ledger='lifelog'），工作时不打扰，闲聊与旧事回响可自然浮起。
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from agentbrain.atomic import atomic_write_text
from agentbrain.config import AppConfig
from agentbrain.diary import (
    _extract_diary_entry_bodies,
    iter_diary_files,
)
from agentbrain.segment import segment_for_index

_NORM_STRIP_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_DEPRECATED_LINE_RE = re.compile(r"(?m)^\s*>\s*已废止[^\n]*\n?")
_LIFELOG_LINE_RE = re.compile(r"^-\s*\[(\d{4}-\d{2}-\d{2})\]\s*(?:\(([^)]+)\))?\s*(.+)$")

# STATE.md 监听槽位（显式排除瞬时流水态「状态.现在」）
_WATCHED_STATE_KEYS = frozenset({"状态.空间", "状态.想添", "状态.念头", "状态.这几天"})
_EXCLUDED_STATE_KEYS = frozenset({"状态.现在"})

_MIN_SENTENCE_CHARS = 8
_STILL_PRESENT_THRESHOLD = 0.60
_DIARY_COVERED_THRESHOLD = 0.45
_LIFELOG_DEDUPE_THRESHOLD = 0.55


def _norm_text(text: str) -> str:
    return _NORM_STRIP_RE.sub("", str(text or "")).lower()


def _bigrams(norm: str) -> set[str]:
    if not norm:
        return set()
    if len(norm) == 1:
        return {norm}
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def bigram_containment(short_text: str, long_text: str) -> float:
    """计算 short_text 的二元组在 long_text 中的包含率：|bi(short) ∩ bi(long)| / |bi(short)|。

    相比 Jaccard，包含率不会因为日记条目较长而被稀释，适合判断「一句小日常是否已在长日记里提过」。
    """
    bi_short = _bigrams(_norm_text(short_text))
    if not bi_short:
        return 0.0
    bi_long = _bigrams(_norm_text(long_text))
    if not bi_long:
        return 0.0
    return len(bi_short & bi_long) / len(bi_short)


def _clean_section_body(text: str) -> str:
    cleaned = _DEPRECATED_LINE_RE.sub("", str(text or ""))
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    return cleaned.strip()


def extract_removed_sentences(old_body: str, new_body: str) -> list[str]:
    """句级 diff：只抽取旧正文里真正被删掉或大幅改写的完整句子，未动过的句子绝不重复留档。"""
    clean_old = _clean_section_body(old_body)
    if not clean_old:
        return []
    clean_new = _clean_section_body(new_body)

    removed: list[str] = []
    seen_norm: set[str] = set()
    for raw_part in _SENTENCE_SPLIT_RE.split(clean_old):
        sent = raw_part.strip(" \t-•—*#")
        if len(sent) < _MIN_SENTENCE_CHARS:
            continue
        norm = _norm_text(sent)
        if len(norm) < 6 or norm in seen_norm:
            continue
        if clean_new and bigram_containment(sent, clean_new) >= _STILL_PRESENT_THRESHOLD:
            continue
        seen_norm.add(norm)
        removed.append(sent)
    return removed


def is_daily_lifelog_target(
    rel_path: str,
    *,
    section_key: str | None = None,
    title: str = "",
) -> bool:
    """判定该次覆盖是否属于日常轨迹监听范围（排除工作页与瞬时态「状态.现在」）。"""
    rel = str(rel_path or "").replace("\\", "/")
    sec = str(section_key or "").strip()

    if rel == "20_LongTerm/Entities/STATE.md":
        if sec in _EXCLUDED_STATE_KEYS or title.strip() == "现在":
            return False
        if sec in _WATCHED_STATE_KEYS:
            return True
        if title.strip() in ("我的空间", "空间", "想添", "念头", "这几天"):
            return True
        return False

    if rel.startswith("20_LongTerm/Facts/"):
        stem = Path(rel).stem
        if "日常" in stem or "创意" in stem:
            return True
        if sec.startswith(("日常.", "创意.")):
            return True
    return False


def lifelog_month_file(config: AppConfig, event_date: str) -> Path:
    """按年月生成 LifeLog 路径：`30_Diary/LifeLog/YYYY/MM.md`。"""
    m = re.match(r"^(\d{4})-(\d{2})", str(event_date or "").strip())
    if m:
        year, month = m.group(1), m.group(2)
    else:
        today = dt.date.today()
        year, month = f"{today.year:04d}", f"{today.month:02d}"
    return config.profile_dir / "30_Diary" / "LifeLog" / year / f"{month}.md"


def is_covered_by_diary(
    config: AppConfig,
    sentence: str,
    *,
    threshold: float = _DIARY_COVERED_THRESHOLD,
) -> bool:
    """判断这句旧日常是否已在公账或私账日记里提过（优先走 diary_fts，无库时降级扫近期日记文件）。"""
    if not sentence.strip():
        return True

    db_path = config.broker.db_path
    checked_db = False
    if db_path.is_file():
        try:
            from agentbrain.index import connect_db

            seg = segment_for_index(sentence)
            tokens = list(dict.fromkeys(t for t in seg.split() if len(t) >= 2))[:24]
            if tokens:
                fts_q = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens)
                with connect_db(db_path) as conn:
                    tbl = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_fts'"
                    ).fetchone()
                    if tbl is not None:
                        cnt_row = conn.execute(
                            "SELECT COUNT(*) AS c FROM diary_entries WHERE ledger IN ('public', 'private')"
                        ).fetchone()
                        if cnt_row is not None and int(cnt_row["c"] or 0) > 0:
                            checked_db = True
                            rows = conn.execute(
                                """
                                SELECT d.content
                                FROM diary_fts f
                                JOIN diary_entries d ON d.id = CAST(f.entry_id AS INTEGER)
                                WHERE diary_fts MATCH ?
                                  AND d.ledger IN ('public', 'private')
                                ORDER BY bm25(diary_fts)
                                LIMIT 12
                                """,
                                (fts_q,),
                            ).fetchall()
                            for r in rows:
                                if bigram_containment(sentence, str(r["content"] or "")) >= threshold:
                                    return True
        except Exception:  # noqa: BLE001
            pass

    if not checked_db:
        # 尚未建 diary_entries 索引时的兜底：直接扫近 14 个公私账日记文件
        for ledger in ("public", "private"):
            for f in iter_diary_files(config, ledger)[:14]:
                try:
                    raw = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                for body in _extract_diary_entry_bodies(raw):
                    if bigram_containment(sentence, body) >= threshold:
                        return True
    return False


def _existing_lifelog_contents(config: AppConfig, target_file: Path) -> list[str]:
    entries: list[str] = []
    if target_file.is_file():
        try:
            for ln in target_file.read_text(encoding="utf-8", errors="replace").splitlines():
                m = _LIFELOG_LINE_RE.match(ln.strip())
                if m:
                    entries.append(m.group(3).strip())
        except OSError:
            pass
    db_path = config.broker.db_path
    if db_path.is_file():
        try:
            from agentbrain.index import connect_db

            with connect_db(db_path) as conn:
                tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='diary_entries'"
                ).fetchone()
                if tbl is not None:
                    rows = conn.execute(
                        "SELECT content FROM diary_entries WHERE ledger = 'lifelog' ORDER BY id DESC LIMIT 100"
                    ).fetchall()
                    for r in rows:
                        c = str(r["content"] or "").strip()
                        if c:
                            entries.append(c)
        except Exception:  # noqa: BLE001
            pass
    return entries


def capture_daily_lifelog(
    config: AppConfig,
    *,
    rel_path: str,
    section_key: str | None,
    title: str,
    old_section_body: str,
    new_section_body: str,
    event_date: str,
    diary_threshold: float = _DIARY_COVERED_THRESHOLD,
) -> list[str]:
    """当日常/状态小节被覆盖时，抽取出真正被替掉且日记未提过的句子写入 LifeLog 并增量索引。"""
    if not is_daily_lifelog_target(rel_path, section_key=section_key, title=title):
        return []
    candidates = extract_removed_sentences(old_section_body, new_section_body)
    if not candidates:
        return []

    target_file = lifelog_month_file(config, event_date)
    existing_lifelog = _existing_lifelog_contents(config, target_file)
    label = str(section_key or title or Path(rel_path).stem).strip()

    to_append: list[str] = []
    for sent in candidates:
        if is_covered_by_diary(config, sent, threshold=diary_threshold):
            continue
        if any(bigram_containment(sent, ex) >= _LIFELOG_DEDUPE_THRESHOLD for ex in existing_lifelog):
            continue
        to_append.append(sent)
        existing_lifelog.append(sent)

    if not to_append:
        return []

    target_file.parent.mkdir(parents=True, exist_ok=True)
    header = f"# {target_file.parent.name}-{target_file.stem} 生活轨迹\n\n"
    existing_raw = target_file.read_text(encoding="utf-8", errors="replace") if target_file.is_file() else header
    if not existing_raw.endswith("\n"):
        existing_raw += "\n"
    lines = [f"- [{event_date}] ({label}) {s}" for s in to_append]
    atomic_write_text(target_file, existing_raw + "\n".join(lines) + "\n")

    try:
        from agentbrain.index import reindex_diary_only

        reindex_diary_only(config, target_file)
    except Exception:  # noqa: BLE001
        pass

    return to_append
