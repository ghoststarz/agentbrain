"""证据打分、1 跳图谱扩散与预算裁剪检索模块。"""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import sqlite3
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentbrain.config import AppConfig, RetrievalConfig
from agentbrain.index import (
    _ensure_chunks_columns,
    _ensure_diary_tables,
    _ensure_media_tables,
    _ensure_notes_columns,
    connect_db,
    derive_note_domain,
    derive_note_fact_kind,
    touch_sections_access,
)
from agentbrain.segment import CJK_STOP_TOKENS, segment_query, segment_text

_logger = logging.getLogger(__name__)

_IDENTIFIER_SPAN_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
_MAX_QUERY_TOKENS = 28
_EXPIRED_MULTIPLIER = 0.15


@dataclass(frozen=True)
class CandidateHit:
    """召回阶段产出的候选命中条目。"""

    note_id: int
    path: str
    title: str
    note_type: str
    score: float
    excerpt: str
    source: str
    trigger_order: int = 100
    weak_evidence: bool = False
    summary: str = ""
    updated: str = ""
    section_keys: tuple[tuple[str, str], ...] = ()
    demoted: bool = False
    section_key: str = ""
    section_heading: str = ""
    section_excerpt: str = ""
    domain: str = ""
    fact_kind: str = "observed"


_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_DEPRECATED_QUOTE_LINE_RE = re.compile(r"^\s*>\s*(?:\*\*|__)?已废止.*$", re.MULTILINE)
_HEADING_PREFIX_RE = re.compile(r"^#{1,6}\s*")

# 已确认过表结构的库路径。`_ensure_chunks_columns()` 里有 PRAGMA table_info 与
# `CREATE TABLE IF NOT EXISTS sections`，在每次检索都执行会拿 schema 锁并让
# 只读连接直接报错。同一进程内每个库只需要跑一次。
_ENSURED_DB_PATHS: set[str] = set()


_INFERRED_PREFIX = "[印象/待印证] "
_INFERRED_TEXT_MARKER_RE = re.compile(r"(?:\[印象/待印证\]|\[待印证\]|fact_kind\s*:\s*inferred)", re.IGNORECASE)
_MAX_SECTIONS_PER_NOTE = 2


def _ensure_chunks_columns_cached(conn: sqlite3.Connection) -> None:
    """每个库路径只做一次结构迁移，避免检索热路径反复执行 DDL。"""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_path = str(row["file"] or "") if row is not None else ""
    except sqlite3.Error:
        db_path = ""
    if db_path and db_path in _ENSURED_DB_PATHS:
        return
    _ensure_notes_columns(conn)
    _ensure_chunks_columns(conn)
    if db_path:
        _ENSURED_DB_PATHS.add(db_path)


def _apply_inferred_prefix(text: str, *, max_len: int | None = None) -> str:
    """为 inferred 推测类条目添加 `[印象/待印证] ` 前缀（幂等不重复添加）。"""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        out = _INFERRED_PREFIX.strip()
    elif cleaned.startswith(("[印象/待印证]", "[待印证]")):
        out = cleaned
    else:
        out = f"{_INFERRED_PREFIX}{cleaned}"
    if max_len is not None and len(out) > max_len:
        out = out[: max(1, max_len - 1)].rstrip() + "…"
    return out



def _clean_summary_text(text: str) -> str:
    """把所有 HTML 注释、`> 已废止...` 行与多余空白从摘要里剔掉，避免注入出注释残渣。"""
    cleaned = _HTML_COMMENT_RE.sub(" ", str(text or ""))
    cleaned = _DEPRECATED_QUOTE_LINE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned


def _resolve_hit_summary(fm: dict[str, Any], excerpt: str) -> str:
    """优先取 frontmatter.summary，缺失时退回清理过的 excerpt 前 100 字。"""
    raw_summary = _clean_summary_text(fm.get("summary"))
    if raw_summary:
        return raw_summary
    fallback = _clean_summary_text(excerpt)
    fallback = _HEADING_PREFIX_RE.sub("", fallback).strip()
    return fallback[:100]


def _parse_date(val: str | None) -> dt.date | None:
    """解析 YYYY-MM-DD 或 ISO 日期字符串。"""
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _compute_token_idf(
    conn: sqlite3.Connection,
    token: str,
    total_notes: int,
) -> float:
    """计算单个有效检索词的归一化 IDF 稀有度。"""
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT c.note_id) AS df
        FROM chunks_fts f
        JOIN chunks c ON c.id = f.rowid
        WHERE chunks_fts MATCH ?
        """,
        (f'"{token}"',),
    ).fetchone()
    df = int(row["df"]) if row else 0
    if df <= 0:
        return 0.0
    denom = max(1.0, math.log(total_notes + 1.0))
    return math.log((total_notes + 1.0) / (df + 0.5)) / denom


def _parse_us_date(us: int | None) -> dt.date | None:
    """把 last_access_us（UTC 微秒时间戳）转成日期。"""
    if not us:
        return None
    try:
        return dt.datetime.fromtimestamp(int(us) / 1_000_000, tz=dt.timezone.utc).date()
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _compute_activity(
    category: str | None,
    note_type: str | None,
    last_activated: str | None,
    created: str | None,
    updated: str | None,
    last_access_us: int | None,
    confidence: float,
    pinned: int,
    half_life_days: float,
    today: dt.date,
    *,
    superseded: bool = False,
) -> float:
    """计算记忆活性 A。

    两类不衰减：
    - `category == "stable_profile"`：稳定画像。
    - 未被取代的 `decision`：决策的价值由「是否被 superseded_by 废止」决定，
      不由距今多少天决定。审计实测 45 篇 ADR 全部按 60 天半衰期衰减，
      90 天后要 2.83 倍证据分才能追平新笔记，等于把长期规则慢慢埋掉。

    其余笔记的衰减锚点取「最近一次被检索 / 激活 / 更新 / 创建」中最新的那个。
    旧实现只认 `last_activated or created or updated`，而检索写入的是
    `last_access_us`（索引里 48/59 有值、`last_activated` 只有 1/59），
    两个字段从不互通，于是更新过、天天被引用的笔记仍按创建日衰老。
    """
    if category == "stable_profile":
        return 1.0
    if note_type == "decision" and not superseded:
        return 1.0

    anchors = [
        _parse_date(last_activated),
        _parse_date(created),
        _parse_date(updated),
        _parse_us_date(last_access_us),
    ]
    valid_anchors = [a for a in anchors if a is not None]
    if not valid_anchors:
        return 1.0
    anchor = max(valid_anchors)

    days = max(0, (today - anchor).days)
    importance = 1.0 if pinned else max(0.0, min(1.0, confidence)) * 0.5
    effective_half_life = max(1.0, half_life_days * (1.0 + 2.0 * importance))
    return float(2.0 ** (-days / effective_half_life))


def _compute_validity(valid_to: str | None, today: dt.date) -> float:
    """计算有效期 V：valid_to 为空或未过期为 1.0，已过期降权为 0.0。"""
    end_date = _parse_date(valid_to)
    if end_date is None:
        return 1.0
    return 1.0 if end_date >= today else 0.0


def _strip_leading_non_body(text: str, title: str | None = None) -> str:
    """跳过 frontmatter 残渣、HTML 注释、`> 已废止` 行、前导笔记标题与 Markdown 标题行，提取正文内容。"""
    cleaned = _HTML_COMMENT_RE.sub("", str(text or ""))
    lines = cleaned.splitlines()
    idx = 0
    if lines and lines[0].strip() == "---":
        idx = 1
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                idx = i + 1
                break

    body_lines: list[str] = []
    norm_title = title.strip() if title else None
    for line in lines[idx:]:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            continue
        if _DEPRECATED_QUOTE_LINE_RE.match(stripped):
            continue
        if not body_lines and norm_title and stripped == norm_title:
            continue
        body_lines.append(stripped)

    if body_lines:
        return "\n".join(body_lines)

    fallback_lines = [
        line.strip()
        for line in lines[idx:]
        if line.strip() and not _DEPRECATED_QUOTE_LINE_RE.match(line.strip())
    ]
    compact = " ".join(fallback_lines)
    compact = re.sub(r"^#+\s*", "", compact)
    return compact


def _make_excerpt(text: str, max_len: int = 240, *, title: str | None = None) -> str:
    """按句子边界生成命中摘要片段（目标 160–240 字，优先句末标点与换行）。"""
    body = _strip_leading_non_body(text, title=title)
    if not body:
        return ""

    compacted = " ".join(body.split())
    min_sentence_len = min(80, max_len // 2)
    min_clause_len = min(40, max_len // 3)
    sentence_re = r"[。！？!?]|(?<!\b\d)(?<!\.)\.(?=\s|$)"

    if len(compacted) <= max_len:
        if compacted[-1] not in "。！？.!?…":
            tail_matches = list(re.finditer(sentence_re, compacted))
            if tail_matches and tail_matches[-1].end() >= min_sentence_len:
                return compacted[: tail_matches[-1].end()]
        return compacted

    window = body[:max_len]
    sentence_matches = list(re.finditer(sentence_re, window))

    if sentence_matches and sentence_matches[-1].end() >= min_sentence_len:
        return " ".join(window[: sentence_matches[-1].end()].split())

    nl_idx = window.rfind("\n")
    if nl_idx >= min_clause_len:
        candidate = " ".join(window[:nl_idx].split())
        if candidate:
            if candidate[-1] not in "。！？.!?…":
                candidate = candidate.rstrip("，,；;：: ") + "…"
            return candidate

    semi_matches = list(re.finditer(r"[；;]", window))
    if semi_matches and semi_matches[-1].start() >= min_clause_len:
        candidate = " ".join(window[: semi_matches[-1].start()].split()).rstrip("，, ")
        if candidate:
            return candidate + "…"

    if sentence_matches:
        return " ".join(window[: sentence_matches[-1].end()].split())

    hard_cut = " ".join(window[: max(1, max_len - 1)].split())
    return hard_cut + "…"


def _make_section_excerpt(
    text: str,
    *,
    title: str | None = None,
    section_heading: str = "",
    fact_kind: str = "observed",
    max_len: int = 140,
) -> str:
    """提取命中小节的紧凑干净正文片段（<=140 字，绝不取整页 frontmatter summary）。"""
    raw_exc = _make_excerpt(text, max_len=max_len, title=title)
    cleaned = " ".join(raw_exc.split()).strip()
    if not cleaned and section_heading:
        cleaned = " ".join(section_heading.split()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(1, max_len - 1)].rstrip() + "…"
    if fact_kind == "inferred":
        cleaned = _apply_inferred_prefix(cleaned, max_len=max_len)
    return cleaned


def _explicitly_mentions_note(query: str, hit_path: str, hit_title: str) -> bool:
    """判断用户查询是否显式点名了某篇笔记的 stem 或 title。"""
    raw_q = str(query or "")
    q_lower = raw_q.lower()
    candidates = {
        Path(hit_path).stem.strip() if hit_path else "",
        str(hit_title or "").strip(),
    }
    for cand in candidates:
        if not cand:
            continue
        if cand.isascii():
            if cand.upper() == "STATE":
                if "STATE" in raw_q or "state.md" in q_lower:
                    return True
            else:
                pattern = rf"(?<![A-Za-z0-9_]){re.escape(cand)}(?![A-Za-z0-9_])"
                if re.search(pattern, raw_q, re.IGNORECASE):
                    return True
        elif cand.lower() in q_lower:
            return True
    return False


def _fetch_connected(
    conn: sqlite3.Connection,
    note_id: int,
    limit: int = 2,
) -> list[dict[str, str]]:
    """获取 1 跳关联节点与 context_line（出边 + 入边，优先类型化关系）。"""
    candidates: list[tuple[int, dict[str, str]]] = []
    seen: set[tuple[str, str]] = set()

    out_rows = conn.execute(
        """
        SELECT dst_title, relation, context_line
        FROM links
        WHERE src_id = ?
        """,
        (note_id,),
    ).fetchall()
    for r in out_rows:
        item = {
            "title": str(r["dst_title"]),
            "relation": str(r["relation"]),
            "context_line": str(r["context_line"]),
        }
        key = (item["title"], item["relation"])
        if key not in seen:
            seen.add(key)
            priority = 0 if item["relation"] != "links_to" else 1
            candidates.append((priority, item))

    in_rows = conn.execute(
        """
        SELECT n.title AS src_title, l.relation, l.context_line
        FROM links l
        JOIN notes n ON n.id = l.src_id
        WHERE l.dst_id = ?
        """,
        (note_id,),
    ).fetchall()
    for r in in_rows:
        item = {
            "title": str(r["src_title"]),
            "relation": str(r["relation"]),
            "context_line": str(r["context_line"]),
        }
        key = (item["title"], item["relation"])
        if key not in seen:
            seen.add(key)
            priority = 0 if item["relation"] != "links_to" else 2
            candidates.append((priority, item))

    candidates.sort(key=lambda pair: pair[0])
    return [item for _, item in candidates[:limit]]


def _key_matches_query(key: str, query: str, query_lower: str) -> bool:
    """Trigger 键匹配：ASCII 键按词边界且忽略大小写，中文/非 ASCII 键用子串匹配。"""
    cleaned = key.strip()
    if not cleaned:
        return False
    if cleaned.isascii():
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(cleaned)}(?![A-Za-z0-9_])"
        return bool(re.search(pattern, query, re.IGNORECASE))
    return cleaned.lower() in query_lower


def _extract_title_id_tokens(title: str) -> set[str]:
    """提取标题中编号型标识符（如 ADR-03、v2、纯数字串）的分词 token 集合。"""
    id_tokens: set[str] = set()
    for span in _IDENTIFIER_SPAN_RE.findall(title):
        if any(ch.isdigit() for ch in span):
            id_tokens.update(segment_text(span))
    return id_tokens


def _token_title_weight(
    token: str,
    title_tokens: AbstractSet[str],
    title_id_tokens: AbstractSet[str],
) -> float:
    """计算查询 token 的标题与标识符加权系数。"""
    if token not in title_tokens:
        return 1.0
    weight = 2.5
    if token in title_id_tokens:
        weight *= 1.5
    return weight


def _cap_query_tokens(tokens: list[str], max_tokens: int = _MAX_QUERY_TOKENS) -> list[str]:
    """长查询保护：token 超过上限时，按区分度（复合标识符 > 含数字/长 ASCII > CJK）截断保留 Top N。"""
    if len(tokens) <= max_tokens:
        return tokens

    def _priority(item: tuple[int, str]) -> tuple[int, int, int]:
        idx, tok = item
        is_compound = 1 if (tok.isascii() and any(c in tok for c in "-_.")) else 0
        has_digit = 1 if (tok.isascii() and any(c.isdigit() for c in tok)) else 0
        tier = 3 if is_compound else (2 if has_digit else (1 if tok.isascii() else 0))
        return (-tier, -len(tok), idx)

    indexed = list(enumerate(tokens))
    top_indexed = sorted(indexed, key=_priority)[:max_tokens]
    top_indexed.sort(key=lambda pair: pair[0])
    return [tok for _, tok in top_indexed]


def recall_trigger(
    conn: sqlite3.Connection,
    query: str,
    *,
    cooldown_blocked: AbstractSet[str] = frozenset(),
    ret_cfg: RetrievalConfig | None = None,
    today: dt.date | None = None,
) -> list[CandidateHit]:
    """Trigger 精确触发召回：支持 keys/keys2、废止/过期降权、order 排序与批量首 chunk 查询。"""
    if not query or not query.strip():
        return []

    _ensure_chunks_columns_cached(conn)
    ref_date = today or dt.date.today()
    superseded_penalty = ret_cfg.superseded_penalty if ret_cfg is not None else 0.3
    query_lower = query.lower()
    rows = conn.execute(
        """
        SELECT id, path, title, type, updated, valid_to, keys_json, keys2_json, trigger_order, domain, fact_kind, fm_json
        FROM notes
        WHERE keys_json IS NOT NULL AND keys_json != '[]'
        """
    ).fetchall()

    matched_rows: list[sqlite3.Row] = []
    for row in rows:
        path = str(row["path"])
        if path in cooldown_blocked:
            continue

        try:
            keys = json.loads(row["keys_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            keys = []
        if not isinstance(keys, list) or not keys:
            continue

        if not any(_key_matches_query(str(k), query, query_lower) for k in keys):
            continue

        try:
            keys2 = json.loads(row["keys2_json"] or "[]")
        except (TypeError, json.JSONDecodeError):
            keys2 = []
        if isinstance(keys2, list) and keys2:
            if not any(_key_matches_query(str(k2), query, query_lower) for k2 in keys2):
                continue

        matched_rows.append(row)

    if not matched_rows:
        return []

    # 单次批量查首 chunk，消除 N+1
    matched_nids = [int(r["id"]) for r in matched_rows]
    placeholders = ",".join("?" for _ in matched_nids)
    first_chunk_by_nid: dict[int, str] = {}
    chunk_rows = conn.execute(
        f"""
        SELECT note_id, text
        FROM chunks
        WHERE note_id IN ({placeholders})
        ORDER BY note_id ASC, idx ASC
        """,
        matched_nids,
    ).fetchall()
    for crow in chunk_rows:
        cnid = int(crow["note_id"])
        if cnid not in first_chunk_by_nid:
            first_chunk_by_nid[cnid] = str(crow["text"])

    hits: list[CandidateHit] = []
    for row in matched_rows:
        nid = int(row["id"])
        path = str(row["path"])
        title = str(row["title"])
        first_text = first_chunk_by_nid.get(nid)
        excerpt = _make_excerpt(first_text, title=title) if first_text is not None else title
        try:
            fm = json.loads(row["fm_json"] or "{}")
            if not isinstance(fm, dict):
                fm = {}
        except (TypeError, json.JSONDecodeError):
            fm = {}
        summary = _resolve_hit_summary(fm, excerpt)
        dom = str(row["domain"] or "").strip() or derive_note_domain(path, title, fm)
        fk = (
            "inferred"
            if (
                str(row["fact_kind"] or "").strip().lower() == "inferred"
                or derive_note_fact_kind(fm) == "inferred"
                or bool(_INFERRED_TEXT_MARKER_RE.search(first_text or ""))
            )
            else "observed"
        )
        if fk == "inferred":
            summary = _apply_inferred_prefix(summary, max_len=120)
            excerpt = _apply_inferred_prefix(excerpt, max_len=240)
        updated = str(row["updated"] or "")
        order = int(row["trigger_order"]) if row["trigger_order"] is not None else 100
        clamped_order = max(0, min(order, 200))
        score = 1.2 + 0.6 * (1.0 - clamped_order / 200.0)

        superseded_by = fm.get("superseded_by")
        validity_v = _compute_validity(row["valid_to"], ref_date)
        demoted = False
        if superseded_by:
            score *= superseded_penalty
            demoted = True
        if validity_v == 0.0:
            score *= _EXPIRED_MULTIPLIER
            demoted = True

        hits.append(
            CandidateHit(
                note_id=nid,
                path=path,
                title=title,
                note_type=row["type"] or "note",
                score=round(score, 4),
                excerpt=excerpt,
                source="trigger",
                trigger_order=order,
                weak_evidence=False,
                summary=summary,
                updated=updated,
                demoted=demoted,
                domain=dom,
                fact_kind=fk,
            )
        )

    hits.sort(key=lambda h: (1 if h.demoted else 0, h.trigger_order, h.path))
    return hits


def recall_fts(
    conn: sqlite3.Connection,
    query: str,
    *,
    ret_cfg: RetrievalConfig,
    today: dt.date | None = None,
) -> tuple[list[CandidateHit], bool]:
    """FTS5 二元组召回：含长查询保护、单字 CJK 兼容、批量查库、乘性过期降权与封顶弱证据回退。"""
    fts_expr, all_tokens, evidence_tokens = segment_query(query)
    if not fts_expr:
        return [], False

    is_single_cjk_only = not evidence_tokens and bool(all_tokens)
    raw_active = evidence_tokens if evidence_tokens else all_tokens
    active_tokens = _cap_query_tokens(raw_active, max_tokens=_MAX_QUERY_TOKENS)
    if not active_tokens:
        return [], False

    if len(active_tokens) != len(raw_active):
        joiner = " AND " if is_single_cjk_only else " OR "
        fts_expr = joiner.join(f'"{t}"' for t in active_tokens)

    total_notes = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
    if total_notes == 0:
        return [], False

    ref_date = today or dt.date.today()
    token_idfs: dict[str, float] = {
        tok: _compute_token_idf(conn, tok, total_notes) for tok in active_tokens
    }

    _ensure_chunks_columns_cached(conn)
    matched_rows = conn.execute(
        """
        SELECT c.id AS chunk_id, c.note_id, c.text, c.seg, c.section_key, c.section_heading, bm25(chunks_fts) AS bm25_rank
        FROM chunks_fts f
        JOIN chunks c ON c.id = f.rowid
        WHERE chunks_fts MATCH ?
        ORDER BY bm25(chunks_fts) ASC
        """,
        (fts_expr,),
    ).fetchall()

    if not matched_rows:
        return [], False

    # 单次批量查 notes、sections 与 links 入度，消除 N+1
    candidate_nids = sorted({int(row["note_id"]) for row in matched_rows})
    placeholders = ",".join("?" for _ in candidate_nids)
    note_rows_cache: dict[int, sqlite3.Row] = {}
    note_title_tokens_cache: dict[int, tuple[set[str], set[str]]] = {}
    for nrow in conn.execute(
        f"SELECT * FROM notes WHERE id IN ({placeholders})",
        candidate_nids,
    ).fetchall():
        nid = int(nrow["id"])
        note_rows_cache[nid] = nrow
        title = str(nrow["title"])
        note_title_tokens_cache[nid] = (
            set(segment_text(title)),
            _extract_title_id_tokens(title),
        )

    candidate_paths = sorted({str(r["path"]) for r in note_rows_cache.values()})
    sec_meta_map: dict[tuple[str, str], tuple[str, str]] = {}
    if candidate_paths:
        p_ph = ",".join("?" for _ in candidate_paths)
        for srow in conn.execute(
            f"""
            SELECT note_path, section_key, heading, COALESCE(fact_kind, 'observed') AS fact_kind
            FROM sections
            WHERE note_path IN ({p_ph})
            """,
            candidate_paths,
        ).fetchall():
            sec_meta_map[(str(srow["note_path"]), str(srow["section_key"]))] = (
                str(srow["heading"] or ""),
                str(srow["fact_kind"] or "observed"),
            )

    in_degree_map: dict[int, int] = {}
    for drow in conn.execute(
        f"SELECT dst_id, COUNT(*) AS cnt FROM links WHERE dst_id IN ({placeholders}) GROUP BY dst_id",
        candidate_nids,
    ).fetchall():
        in_degree_map[int(drow["dst_id"])] = int(drow["cnt"])

    # 按 (nid, section_key) 聚合打分，防止多小节大类页整页折叠
    group_best_chunk: dict[tuple[int, str], tuple[float, str, str]] = {}
    group_best_bm25: dict[tuple[int, str], tuple[float, str, str]] = {}
    group_matched_tokens: dict[tuple[int, str], set[str]] = {}
    header_title_tokens: dict[int, set[str]] = {}
    nid_has_nonempty_sec: set[int] = set()

    for row in matched_rows:
        nid = int(row["note_id"])
        nrow = note_rows_cache.get(nid)
        if nrow is None:
            continue
        title_tokens, title_id_tokens = note_title_tokens_cache[nid]
        sec_key = str(row["section_key"] or "").strip()
        sec_heading = str(row["section_heading"] or "").strip()

        seg_tokens = set(str(row["seg"]).split())
        hit_tokens = {t for t in active_tokens if t in seg_tokens}
        chunk_c = sum(
            token_idfs.get(t, 0.0) * _token_title_weight(t, title_tokens, title_id_tokens)
            for t in hit_tokens
        )

        if not sec_key:
            header_title_tokens.setdefault(nid, set()).update(hit_tokens & title_tokens)
        elif hit_tokens:
            nid_has_nonempty_sec.add(nid)

        gkey = (nid, sec_key)
        group_matched_tokens.setdefault(gkey, set()).update(hit_tokens)
        prev = group_best_chunk.get(gkey)
        if prev is None or chunk_c > prev[0]:
            group_best_chunk[gkey] = (chunk_c, str(row["text"]), sec_heading)

        bm25_rank = float(row["bm25_rank"])
        prev_bm25 = group_best_bm25.get(gkey)
        if prev_bm25 is None or bm25_rank < prev_bm25[0]:
            group_best_bm25[gkey] = (bm25_rank, str(row["text"]), sec_heading)

    # 长查询温和饱和：token 超过 12 个时按 sqrt(12 / N) 压缩 evidence_c，防无关长文靠凑高频词霸榜
    long_query_scale = (
        1.0 / math.sqrt(len(active_tokens) / 12.0) if len(active_tokens) > 12 else 1.0
    )

    def _resolve_meta(note_row: sqlite3.Row, sec_key: str, raw_heading: str, chunk_text: str) -> tuple[dict[str, Any], str, str, str]:
        path = str(note_row["path"])
        title = str(note_row["title"])
        try:
            fm_obj = json.loads(note_row["fm_json"] or "{}")
            if not isinstance(fm_obj, dict):
                fm_obj = {}
        except (TypeError, json.JSONDecodeError):
            fm_obj = {}
        dom = str(note_row["domain"] or "").strip() or derive_note_domain(path, title, fm_obj)
        note_fk = (
            "inferred"
            if (
                str(note_row["fact_kind"] or "").strip().lower() == "inferred"
                or derive_note_fact_kind(fm_obj) == "inferred"
            )
            else "observed"
        )
        sec_heading = raw_heading
        sec_fk = note_fk
        if sec_key:
            meta_pair = sec_meta_map.get((path, sec_key))
            if meta_pair is not None:
                if not sec_heading and meta_pair[0]:
                    sec_heading = meta_pair[0]
                if meta_pair[1] == "inferred":
                    sec_fk = "inferred"
        if _INFERRED_TEXT_MARKER_RE.search(chunk_text) or _INFERRED_TEXT_MARKER_RE.search(sec_heading):
            sec_fk = "inferred"
        return fm_obj, dom, sec_fk, sec_heading

    per_note_candidates: dict[int, list[CandidateHit]] = {}
    for (nid, sec_key), raw_toks in group_matched_tokens.items():
        if not sec_key and nid in nid_has_nonempty_sec:
            continue
        note_row = note_rows_cache.get(nid)
        if note_row is None:
            continue
        matched_toks = set(raw_toks)
        if sec_key and matched_toks and nid in header_title_tokens:
            matched_toks |= header_title_tokens[nid]
        title_tokens, title_id_tokens = note_title_tokens_cache[nid]

        raw_evidence_c = sum(token_idfs.get(t, 0.0) for t in matched_toks)
        if raw_evidence_c < ret_cfg.min_evidence:
            continue

        evidence_c = (
            sum(
                token_idfs.get(t, 0.0) * _token_title_weight(t, title_tokens, title_id_tokens)
                for t in matched_toks
            )
            * long_query_scale
        )

        best_chunk_c, best_chunk_text, raw_sec_heading = group_best_chunk[(nid, sec_key)]
        del best_chunk_c
        fm, dom, fk, sec_heading = _resolve_meta(note_row, sec_key, raw_sec_heading, best_chunk_text)
        superseded_by = fm.get("superseded_by")
        activity_a = _compute_activity(
            category=note_row["category"],
            note_type=note_row["type"],
            last_activated=note_row["last_activated"],
            created=note_row["created"],
            updated=note_row["updated"],
            last_access_us=note_row["last_access_us"],
            confidence=float(note_row["confidence"] or 1.0),
            pinned=int(note_row["pinned"] or 0),
            half_life_days=ret_cfg.half_life_days,
            today=ref_date,
            superseded=bool(superseded_by),
        )
        validity_v = _compute_validity(note_row["valid_to"], ref_date)

        in_degree = in_degree_map.get(nid, 0)
        hub_h = min(1.0, in_degree / 10.0)

        base_score = (evidence_c * activity_a) + 0.30 * hub_h + 0.10
        if validity_v == 0.0:
            base_score *= _EXPIRED_MULTIPLIER
        final_score = base_score * ret_cfg.superseded_penalty if superseded_by else base_score

        path_str = str(note_row["path"])
        title_str = str(note_row["title"])
        excerpt = _make_excerpt(best_chunk_text, title=title_str)
        summary = _resolve_hit_summary(fm, excerpt)
        sec_excerpt = (
            _make_section_excerpt(
                best_chunk_text,
                title=title_str,
                section_heading=sec_heading,
                fact_kind=fk,
                max_len=140,
            )
            if sec_key
            else ""
        )
        if fk == "inferred":
            summary = _apply_inferred_prefix(summary, max_len=120)
            excerpt = _apply_inferred_prefix(excerpt, max_len=240)

        sec_refs = ((path_str, sec_key),) if sec_key else ()
        per_note_candidates.setdefault(nid, []).append(
            CandidateHit(
                note_id=nid,
                path=path_str,
                title=title_str,
                note_type=note_row["type"] or "note",
                score=round(final_score, 4),
                excerpt=excerpt,
                source="fts",
                weak_evidence=False,
                summary=summary,
                updated=str(note_row["updated"] or ""),
                section_keys=sec_refs,
                section_key=sec_key,
                section_heading=sec_heading,
                section_excerpt=sec_excerpt,
                domain=dom,
                fact_kind=fk,
            )
        )

    scored_hits: list[CandidateHit] = []
    for _nid, cands in per_note_candidates.items():
        cands.sort(key=lambda h: (h.score, h.section_key), reverse=True)
        scored_hits.extend(cands[:_MAX_SECTIONS_PER_NOTE])

    evidence_bypassed = False
    if not scored_hits and any(len(t) >= 2 for t in evidence_tokens):
        evidence_bypassed = True
        eligible_bm25: list[tuple[tuple[int, str], tuple[float, str, str]]] = [
            (gkey, val)
            for gkey, val in group_best_bm25.items()
            if not (not gkey[1] and gkey[0] in nid_has_nonempty_sec)
        ]
        eligible_bm25.sort(key=lambda item: item[1][0])
        capped_bm25: list[tuple[tuple[int, str], tuple[float, str, str]]] = []
        nid_counts: dict[int, int] = {}
        for gkey, val in eligible_bm25:
            cnt = nid_counts.get(gkey[0], 0)
            if cnt >= _MAX_SECTIONS_PER_NOTE:
                continue
            nid_counts[gkey[0]] = cnt + 1
            capped_bm25.append((gkey, val))
            if len(capped_bm25) >= ret_cfg.seed_k:
                break

        raw_scores = [max(0.0, -item[1][0]) for item in capped_bm25]
        max_raw = max(raw_scores) if raw_scores else 0.0
        for idx, ((nid, sec_key), (bm25_rank, best_text, raw_sec_heading)) in enumerate(capped_bm25):
            note_row = note_rows_cache.get(nid)
            if note_row is None:
                continue
            raw_bm25 = max(0.0, -bm25_rank)
            if max_raw > 0.0:
                norm_score = min(0.5, max(1e-6, 0.5 * (raw_bm25 / max_raw)))
            else:
                norm_score = min(0.5, 0.5 / (idx + 1))
            fm_weak, dom_w, fk_w, sec_heading_w = _resolve_meta(
                note_row, sec_key, raw_sec_heading, best_text
            )
            if fm_weak.get("superseded_by"):
                norm_score *= ret_cfg.superseded_penalty
            if _compute_validity(note_row["valid_to"], ref_date) == 0.0:
                norm_score *= _EXPIRED_MULTIPLIER
            path_str = str(note_row["path"])
            title_str = str(note_row["title"])
            weak_excerpt = _make_excerpt(best_text, title=title_str)
            weak_summary = _resolve_hit_summary(fm_weak, weak_excerpt)
            weak_sec_excerpt = (
                _make_section_excerpt(
                    best_text,
                    title=title_str,
                    section_heading=sec_heading_w,
                    fact_kind=fk_w,
                    max_len=140,
                )
                if sec_key
                else ""
            )
            if fk_w == "inferred":
                weak_summary = _apply_inferred_prefix(weak_summary, max_len=120)
                weak_excerpt = _apply_inferred_prefix(weak_excerpt, max_len=240)
            sec_refs_w = ((path_str, sec_key),) if sec_key else ()
            scored_hits.append(
                CandidateHit(
                    note_id=nid,
                    path=path_str,
                    title=title_str,
                    note_type=note_row["type"] or "note",
                    score=round(norm_score, 6),
                    excerpt=weak_excerpt,
                    source="fts_weak",
                    weak_evidence=True,
                    summary=weak_summary,
                    updated=str(note_row["updated"] or ""),
                    section_keys=sec_refs_w,
                    section_key=sec_key,
                    section_heading=sec_heading_w,
                    section_excerpt=weak_sec_excerpt,
                    domain=dom_w,
                    fact_kind=fk_w,
                )
            )
        scored_hits.sort(key=lambda h: (h.score, h.updated), reverse=True)
    else:
        scored_hits.sort(key=lambda h: (h.score, h.updated), reverse=True)

    return scored_hits, evidence_bypassed


def _inject_cost(hit: dict[str, Any]) -> int:
    """估算一条命中在注入侧占用的字符数（兼容整页摘要与 `- <stem> › <section_heading> — <section_excerpt>`）。"""
    path = str(hit.get("path") or "").strip()
    if path:
        name = Path(path).stem
    else:
        raw_title = str(hit.get("title") or "").strip()
        name = raw_title[:-3] if raw_title.lower().endswith(".md") else raw_title
    sec_heading = " ".join(str(hit.get("section_heading") or "").split()).strip()
    sec_excerpt = " ".join(str(hit.get("section_excerpt") or "").split()).strip()
    if sec_heading or sec_excerpt:
        body = sec_excerpt
        if not body:
            body = " ".join(str(hit.get("summary") or "").split()).strip()
        if not body:
            body = " ".join(str(hit.get("excerpt") or "").split()).strip()[:100]
        if len(body) > 140:
            body = body[:139].rstrip() + "…"
        if sec_heading:
            return len(f"- {name} › {sec_heading} — {body}") + 1
        return len(f"- {name} — {body}") + 1

    summary = " ".join(str(hit.get("summary") or "").split()).strip()
    if not summary:
        summary = " ".join(str(hit.get("excerpt") or "").split()).strip()[:100]
    if len(summary) > 120:
        summary = summary[:119].rstrip() + "…"
    return len(f"- {name} — {summary}") + 1


def _is_hit_cooldown_blocked(hit: CandidateHit, cooldown_blocked: AbstractSet[str]) -> bool:
    if not cooldown_blocked:
        return False
    if hit.path in cooldown_blocked:
        return True
    sec_key = str(hit.section_key or "").strip()
    return bool(sec_key and f"{hit.path}#{sec_key}" in cooldown_blocked)


def _hit_slot_id(hit: CandidateHit) -> str:
    sec_key = str(hit.section_key or "").strip()
    return f"{hit.path}#{sec_key}" if sec_key else hit.path


def rank_and_budget(
    conn: sqlite3.Connection,
    trigger_hits: list[CandidateHit],
    fts_hits: list[CandidateHit],
    *,
    k: int,
    hops: int,
    budget_limit: int,
    cooldown_blocked: AbstractSet[str] = frozenset(),
    evidence_bypassed: bool = False,
    include_connected: bool = True,
    include_excerpt: bool = True,
) -> dict[str, Any]:
    """合并 Trigger 命中与 FTS 兜底命中，支持小节级去重与冷却，防 trigger 霸榜并执行预算裁剪。"""
    active_triggers: list[CandidateHit] = []
    demoted_triggers: list[CandidateHit] = []
    seen_trig: set[str] = set()
    for hit in trigger_hits:
        slot = _hit_slot_id(hit)
        if _is_hit_cooldown_blocked(hit, cooldown_blocked) or slot in seen_trig:
            continue
        seen_trig.add(slot)
        if hit.demoted:
            demoted_triggers.append(hit)
        else:
            active_triggers.append(hit)

    filtered_fts: list[CandidateHit] = []
    seen_fts: set[str] = set()
    for hit in fts_hits:
        slot = _hit_slot_id(hit)
        if _is_hit_cooldown_blocked(hit, cooldown_blocked) or slot in seen_fts:
            continue
        seen_fts.add(slot)
        filtered_fts.append(hit)

    active_trig_paths = {h.path for h in active_triggers}
    non_trig_fts = [h for h in filtered_fts if h.path not in active_trig_paths or bool(h.section_key)]
    trigger_cap = max(1, k // 2)

    seen_slots: set[str] = set()
    per_path_counts: dict[str, int] = {}
    sectioned_paths_in_merged: set[str] = set()
    merged: list[CandidateHit] = []

    def _try_accept(hit: CandidateHit) -> bool:
        slot = _hit_slot_id(hit)
        if slot in seen_slots:
            return False
        if not hit.section_key and hit.path in sectioned_paths_in_merged:
            return False
        if per_path_counts.get(hit.path, 0) >= _MAX_SECTIONS_PER_NOTE:
            return False
        seen_slots.add(slot)
        per_path_counts[hit.path] = per_path_counts.get(hit.path, 0) + 1
        if hit.section_key:
            sectioned_paths_in_merged.add(hit.path)
        merged.append(hit)
        return True

    # 若未降权 trigger 与非 trigger FTS 总量超 k，限制 trigger 优先槽位不超过 max(1, k // 2)，
    # 防止 3-5 条固定 1.5 分的 trigger 把高相关 FTS 全挤掉。
    if len(active_triggers) > trigger_cap and (len(active_triggers) + len(non_trig_fts) > k):
        primary_triggers = active_triggers[:trigger_cap]
        overflow_triggers = active_triggers[trigger_cap:]
    else:
        primary_triggers = active_triggers
        overflow_triggers = []

    for hit in primary_triggers:
        _try_accept(hit)

    if len(merged) < k:
        for hit in filtered_fts:
            _try_accept(hit)
            if len(merged) >= k:
                break

    if len(merged) < k:
        for hit in (*overflow_triggers, *demoted_triggers):
            _try_accept(hit)
            if len(merged) >= k:
                break

    seeds = merged[:k]
    materialized: list[dict[str, Any]] = []
    for cand in seeds:
        connected = _fetch_connected(conn, cand.note_id) if (include_connected and hops >= 1) else []
        source = "fts_weak" if (cand.weak_evidence and cand.source != "trigger") else cand.source
        excerpt_val = cand.excerpt if include_excerpt else ""
        item: dict[str, Any] = {
            "path": cand.path,
            "title": cand.title,
            "type": cand.note_type,
            "score": cand.score,
            "source": source,
            "summary": cand.summary or cand.excerpt[:100],
            "excerpt": excerpt_val,
            "section_key": cand.section_key,
            "section_heading": cand.section_heading,
            "section_excerpt": cand.section_excerpt if cand.section_key else "",
            "domain": cand.domain,
            "fact_kind": cand.fact_kind,
            "updated": cand.updated,
            "connected": connected,
        }
        if cand.weak_evidence and cand.source != "trigger":
            item["weak_evidence"] = True
        materialized.append(item)

    final_hits: list[dict[str, Any]] = []
    truncated = False
    used_chars = 0
    for hit in materialized:
        hit_len = _inject_cost(hit)
        if final_hits and (used_chars + hit_len > budget_limit):
            truncated = True
            break
        final_hits.append(hit)
        used_chars += hit_len

    if len(materialized) > len(final_hits) and len(final_hits) < len(seeds):
        truncated = True

    result: dict[str, Any] = {
        "hits": final_hits,
        "truncated": truncated,
        "total_chars": used_chars,
    }
    if final_hits and (evidence_bypassed or all(bool(h.get("weak_evidence")) for h in final_hits)) and all(
        bool(h.get("weak_evidence")) for h in final_hits
    ):
        result["evidence_gate"] = "bypassed"
    return result


def search_notes(
    config: AppConfig,
    query: str,
    today: dt.date | None = None,
    max_chars_override: int | None = None,
    k_override: int | None = None,
    hops_override: int | None = None,
    cooldown_blocked: AbstractSet[str] = frozenset(),
    *,
    include_connected: bool = True,
    include_excerpt: bool = True,
    note_types: list[str] | None = None,
    path_prefix: str | None = None,
    exclude_domains: AbstractSet[str] = frozenset(),
) -> dict[str, Any]:
    """执行三段式检索：Trigger 精确触发 -> FTS5 兜底补齐 -> 1 跳扩散与预算裁剪。"""
    db_path = config.broker.db_path
    if not db_path.exists():
        return {"hits": [], "truncated": False, "total_chars": 0}

    ref_date = today or dt.date.today()
    ret_cfg = config.memory.retrieval
    seed_k = max(1, k_override) if k_override is not None else ret_cfg.seed_k
    hops = max(0, hops_override) if hops_override is not None else ret_cfg.hops
    budget_limit = min(
        max_chars_override if max_chars_override is not None else ret_cfg.max_chars,
        ret_cfg.hard_max_chars,
    )

    allowed_types = (
        {str(t).strip().lower() for t in note_types if str(t).strip()}
        if note_types
        else None
    )
    norm_prefix = (
        str(path_prefix).replace("\\", "/").strip().lstrip("/")
        if path_prefix
        else ""
    )
    excluded_domains_lower = (
        {str(d).strip().lower() for d in exclude_domains if str(d).strip()}
        if exclude_domains
        else set()
    )

    def _matches_filters(hit: CandidateHit) -> bool:
        if allowed_types is not None and str(hit.note_type or "").strip().lower() not in allowed_types:
            return False
        if norm_prefix and not hit.path.replace("\\", "/").startswith(norm_prefix):
            return False
        if excluded_domains_lower:
            dom = str(hit.domain or "").strip().lower()
            if dom and dom in excluded_domains_lower and not _explicitly_mentions_note(query, hit.path, hit.title):
                return False
        return True

    with connect_db(db_path) as conn:
        total_notes = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
        rev_row = conn.execute(
            "SELECT revision FROM rev WHERE scope = ?",
            (config.memory.profile,),
        ).fetchone()
        current_rev = int(rev_row["revision"]) if rev_row else 0
        if total_notes == 0:
            return {"hits": [], "truncated": False, "total_chars": 0, "revision": current_rev}

        trigger_hits = recall_trigger(
            conn,
            query,
            cooldown_blocked=cooldown_blocked,
            ret_cfg=ret_cfg,
            today=ref_date,
        )
        fts_hits, evidence_bypassed = recall_fts(
            conn,
            query,
            ret_cfg=ret_cfg,
            today=ref_date,
        )
        if allowed_types is not None or norm_prefix or excluded_domains_lower:
            trigger_hits = [h for h in trigger_hits if _matches_filters(h)]
            fts_hits = [h for h in fts_hits if _matches_filters(h)]

        result = rank_and_budget(
            conn,
            trigger_hits,
            fts_hits,
            k=seed_k,
            hops=hops,
            budget_limit=budget_limit,
            cooldown_blocked=cooldown_blocked,
            evidence_bypassed=evidence_bypassed,
            include_connected=include_connected,
            include_excerpt=include_excerpt,
        )
        result["revision"] = current_rev
        final_hit_list = list(result.get("hits") or [])
        hit_paths = list(dict.fromkeys(str(h["path"]) for h in final_hit_list if h.get("path")))
        now_us = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1_000_000)
        section_refs: set[tuple[str, str]] = set()
        for h in final_hit_list:
            if h.get("source") == "trigger":
                continue
            hpath = str(h.get("path") or "")
            hsec = str(h.get("section_key") or "").strip()
            if hpath and hsec:
                section_refs.add((hpath, hsec))
        if hit_paths:
            try:
                _ensure_notes_columns(conn)
                conn.executemany(
                    "UPDATE notes SET last_access_us = MAX(COALESCE(last_access_us, 0), ?) WHERE path = ?",
                    [(now_us, p) for p in hit_paths],
                )
                conn.commit()
            except Exception as exc:  # noqa: BLE001
                _logger.debug("search_notes failed to update last_access_us (ignored): %s", exc)
    if section_refs:
        touch_sections_access(config, section_refs, now_us=now_us)
    return result


def search_diary(
    config: AppConfig,
    query: str,
    *,
    ledger: str = "all",
    days: int | None = None,
    k: int = 5,
    max_chars: int = 600,
    min_score: float = 0.48,
    can_casual: bool = True,
) -> dict[str, Any]:
    """双轨情景记忆检索：查物理隔离的 `diary_fts`，做时间衰减、同日公私账互补配对与故事线正序输出。"""
    db_path = config.broker.db_path
    if not db_path.exists() or not str(query or "").strip():
        return {"hits": [], "total_chars": 0, "truncated": False}

    eff_k = max(1, int(k))
    eff_max_chars = max(1, int(max_chars))
    eff_min_score = float(min_score)
    clean_ledger = str(ledger or "all").strip().lower()
    if clean_ledger not in ("all", "public", "private", "lifelog"):
        clean_ledger = "all"
    if config.memory.diary_gate and not can_casual:
        clean_ledger = "public"

    fts_expr, all_tokens, evidence_tokens = segment_query(query)
    if not fts_expr:
        return {"hits": [], "total_chars": 0, "truncated": False}

    is_single_cjk_only = not evidence_tokens and bool(all_tokens)
    raw_active = evidence_tokens if evidence_tokens else all_tokens
    active_tokens = _cap_query_tokens(raw_active, max_tokens=_MAX_QUERY_TOKENS)
    if not active_tokens:
        return {"hits": [], "total_chars": 0, "truncated": False}

    if len(active_tokens) != len(raw_active):
        joiner = " AND " if is_single_cjk_only else " OR "
        fts_expr = joiner.join(f'"{t}"' for t in active_tokens)

    half_life = max(
        1.0,
        float(getattr(config.memory.retrieval, "diary_half_life_days", 60.0)),
    )
    today = dt.date.today()
    min_date_str = (
        (today - dt.timedelta(days=max(0, int(days)))).isoformat()
        if days is not None
        else None
    )

    with connect_db(db_path) as conn:
        _ensure_diary_tables(conn)
        total_diary = int(conn.execute("SELECT COUNT(*) FROM diary_entries").fetchone()[0])
        if total_diary == 0:
            return {"hits": [], "total_chars": 0, "truncated": False}

        where_clauses = ["diary_fts MATCH ?"]
        params: list[Any] = [fts_expr]
        if clean_ledger in ("public", "private", "lifelog"):
            where_clauses.append("e.ledger = ?")
            params.append(clean_ledger)
        if min_date_str is not None:
            where_clauses.append("e.entry_date >= ?")
            params.append(min_date_str)

        sql = f"""
            SELECT
                e.id, e.entry_date, e.time_hm, e.ledger, e.kind,
                COALESCE(e.occurred_hint, '') AS occurred_hint, e.content,
                f.segmented_text, bm25(diary_fts) AS bm25_rank
            FROM diary_fts f
            JOIN diary_entries e ON e.id = f.entry_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25(diary_fts) ASC
            LIMIT 60
        """
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            return {"hits": [], "total_chars": 0, "truncated": False}

        # 归一化 BM25 并结合查询词覆盖率与时间衰减计算最终分数
        raw_bm25_vals = [max(0.0, -float(r["bm25_rank"])) for r in rows]
        max_bm25 = max(raw_bm25_vals) if raw_bm25_vals else 0.0
        denom_tokens = max(1, min(len(active_tokens), 6))

        scored_core: list[dict[str, Any]] = []
        for idx, row in enumerate(rows):
            seg_set = set(str(row["segmented_text"] or "").split())
            hit_toks = [t for t in active_tokens if t in seg_set]
            if not hit_toks:
                continue
            if len(active_tokens) >= 4 and len(hit_toks) < 2:
                continue
            coverage = min(1.0, len(hit_toks) / denom_tokens)
            bm25_norm = (
                (raw_bm25_vals[idx] / max_bm25)
                if max_bm25 > 0.0
                else (1.0 / (idx + 1))
            )
            relevance = 0.65 * coverage + 0.35 * bm25_norm

            edate = _parse_date(str(row["entry_date"]))
            age_days = max(0, (today - edate).days) if edate is not None else 0
            decay = float(2.0 ** (-age_days / half_life))
            score = round(relevance * decay, 4)
            if score < eff_min_score:
                continue

            scored_core.append(
                {
                    "id": int(row["id"]),
                    "entry_date": str(row["entry_date"]),
                    "time_hm": str(row["time_hm"]),
                    "ledger": str(row["ledger"]),
                    "kind": str(row["kind"]),
                    "occurred_hint": str(row["occurred_hint"] or ""),
                    "content": str(row["content"]),
                    "score": score,
                    "paired": False,
                    "seg_set": seg_set,
                }
            )

        if not scored_core:
            return {"hits": [], "total_chars": 0, "truncated": False}

        scored_core.sort(key=lambda item: (item["score"], item["entry_date"], item["time_hm"]), reverse=True)
        core_limit = min(3, eff_k)
        selected_by_id: dict[int, dict[str, Any]] = {}
        core_picks = scored_core[:core_limit]
        for item in core_picks:
            selected_by_id[item["id"]] = item

        # 同日公私账互补配对（仅当允许读写双账本时启用）
        query_token_set = {t for t in active_tokens if t not in CJK_STOP_TOKENS}
        if clean_ledger == "all" and len(selected_by_id) < eff_k:
            for core in core_picks:
                if len(selected_by_id) >= eff_k:
                    break
                other_ledger = "private" if core["ledger"] == "public" else "public"
                core_content_tokens = {
                    t for t in core["seg_set"] if len(t) >= 2 and t not in CJK_STOP_TOKENS
                }
                match_pool = query_token_set | core_content_tokens
                if not match_pool:
                    continue
                same_day_rows = conn.execute(
                    """
                    SELECT e.id, e.entry_date, e.time_hm, e.ledger, e.kind,
                           COALESCE(e.occurred_hint, '') AS occurred_hint, e.content, f.segmented_text
                    FROM diary_entries e
                    JOIN diary_fts f ON f.entry_id = e.id
                    WHERE e.entry_date = ? AND e.ledger = ?
                    """,
                    (core["entry_date"], other_ledger),
                ).fetchall()
                best_pair: tuple[int, dict[str, Any]] | None = None
                for srow in same_day_rows:
                    sid = int(srow["id"])
                    if sid in selected_by_id:
                        continue
                    s_tokens = {
                        t
                        for t in str(srow["segmented_text"] or "").split()
                        if len(t) >= 2 and t not in CJK_STOP_TOKENS
                    }
                    overlap = len(s_tokens & match_pool)
                    if overlap <= 0:
                        continue
                    cand_pair = {
                        "id": sid,
                        "entry_date": str(srow["entry_date"]),
                        "time_hm": str(srow["time_hm"]),
                        "ledger": str(srow["ledger"]),
                        "kind": str(srow["kind"]),
                        "occurred_hint": str(srow["occurred_hint"] or ""),
                        "content": str(srow["content"]),
                        "score": round(core["score"] * 0.85, 4),
                        "paired": True,
                    }
                    if best_pair is None or overlap > best_pair[0]:
                        best_pair = (overlap, cand_pair)
                if best_pair is not None:
                    selected_by_id[best_pair[1]["id"]] = best_pair[1]

        # 若仍不足 k 条，补入剩余高分核心命中
        if len(selected_by_id) < eff_k:
            for item in scored_core[core_limit:]:
                if item["id"] not in selected_by_id:
                    selected_by_id[item["id"]] = item
                    if len(selected_by_id) >= eff_k:
                        break

    # 按时间正序排列，形成成串故事线
    ordered = sorted(
        selected_by_id.values(),
        key=lambda item: (item["entry_date"], item["time_hm"], item["id"]),
    )[:eff_k]

    final_hits: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False
    for item in ordered:
        content = str(item["content"])
        cost = len(content)
        if final_hits and (total_chars + cost > eff_max_chars):
            truncated = True
            break
        if not final_hits and cost > eff_max_chars:
            content = content[: max(1, eff_max_chars - 1)] + "…"
            cost = len(content)
            truncated = True
        final_hits.append(
            {
                "entry_date": item["entry_date"],
                "time_hm": item["time_hm"],
                "ledger": item["ledger"],
                "kind": item["kind"],
                "occurred_hint": str(item.get("occurred_hint") or ""),
                "content": content,
                "score": float(item["score"]),
                "paired": bool(item["paired"]),
            }
        )
        total_chars += cost

    return {
        "hits": final_hits,
        "total_chars": total_chars,
        "truncated": truncated,
    }


def filter_hits_for_inject(result: dict[str, Any], min_score: float) -> dict[str, Any]:
    """prefetch 注入用噪声抑制：丢弃 weak_evidence=True 或 score < min_score 的命中。"""
    raw_hits = list(result.get("hits") or [])
    kept = [
        h
        for h in raw_hits
        if not bool(h.get("weak_evidence")) and float(h.get("score") or 0.0) >= min_score
    ]
    filtered = dict(result)
    filtered["hits"] = kept
    if not kept:
        filtered["truncated"] = False
        filtered["total_chars"] = 0
        filtered.pop("evidence_gate", None)
    else:
        filtered["total_chars"] = sum(_inject_cost(h) for h in kept)
    return filtered


def search_media(
    config: AppConfig,
    query: str = "",
    *,
    media_type: str | None = None,
    k: int = 5,
    can_casual: bool = False,
    min_score: float = 0.0,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """在物理隔离的 media_assets + media_fts 中检索精选多模态记忆。

    - 若 query 为空或为 '*'，按 created 倒序返回最近 k 条；
    - private=1 的资产仅在 can_casual=True 时返回；
    - 每条结果动态附带本机 asset_abs_path（不依赖跨机绝对路径）。
    """
    db_path = config.broker.db_path
    if not db_path.exists():
        return {"hits": [], "total_chars": 0, "truncated": False}

    eff_k = max(1, min(int(k), 20))
    eff_min_score = max(0.0, float(min_score))
    eff_max_chars = (
        max(80, int(max_chars))
        if max_chars is not None
        else max(200, int(config.memory.media.inject_max_chars or 400) * 4)
    )
    clean_type = str(media_type or "").strip().lower()
    if clean_type not in ("", "all", "image", "video", "audio"):
        return {"hits": [], "total_chars": 0, "truncated": False}

    profile_dir = config.profile_dir
    clean_query = str(query or "").strip()

    def _row_to_hit(row: sqlite3.Row, score: float) -> dict[str, Any]:
        asset_rel = str(row["asset_rel_path"])
        try:
            tags = json.loads(str(row["tags_json"] or "[]"))
        except json.JSONDecodeError:
            tags = []
        try:
            related = json.loads(str(row["related_json"] or "[]"))
        except json.JSONDecodeError:
            related = []
        return {
            "media_id": str(row["media_id"]),
            "title": str(row["title"]),
            "media_type": str(row["media_type"]),
            "created": str(row["created"]),
            "reason": str(row["reason"]),
            "visual_summary": str(row["visual_summary"]),
            "tags": tags if isinstance(tags, list) else [],
            "related": related if isinstance(related, list) else [],
            "card_rel_path": str(row["card_rel_path"]),
            "asset_rel_path": asset_rel,
            "asset_abs_path": str((profile_dir / asset_rel).resolve()),
            "size_bytes": int(row["size_bytes"] or 0),
            "duration_sec": row["duration_sec"],
            "private": bool(row["private"]),
            "score": round(float(score), 4),
        }

    with connect_db(db_path) as conn:
        _ensure_media_tables(conn)
        total_media = int(conn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0])
        if total_media == 0:
            return {"hits": [], "total_chars": 0, "truncated": False}

        # 空查询或 '*'：按创建时间倒序列出最近收藏
        if not clean_query or clean_query == "*":
            where_clauses: list[str] = []
            params: list[Any] = []
            if not can_casual:
                where_clauses.append("private = 0")
            if clean_type in ("image", "video", "audio"):
                where_clauses.append("media_type = ?")
                params.append(clean_type)
            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            rows = conn.execute(
                f"""
                SELECT * FROM media_assets
                {where_sql}
                ORDER BY created DESC, id DESC
                LIMIT ?
                """,
                (*params, eff_k),
            ).fetchall()
            hits = [_row_to_hit(r, 1.0) for r in rows]
            total_chars = sum(len(h["title"]) + len(h["reason"]) + len(h["visual_summary"]) for h in hits)
            return {"hits": hits, "total_chars": total_chars, "truncated": False}

        fts_expr, all_tokens, evidence_tokens = segment_query(clean_query)
        if not fts_expr:
            return {"hits": [], "total_chars": 0, "truncated": False}

        is_single_cjk_only = not evidence_tokens and bool(all_tokens)
        raw_active = evidence_tokens if evidence_tokens else all_tokens
        active_tokens = _cap_query_tokens(raw_active, max_tokens=_MAX_QUERY_TOKENS)
        if not active_tokens:
            return {"hits": [], "total_chars": 0, "truncated": False}
        if len(active_tokens) != len(raw_active):
            joiner = " AND " if is_single_cjk_only else " OR "
            fts_expr = joiner.join(f'"{t}"' for t in active_tokens)

        where_clauses = ["media_fts MATCH ?"]
        params = [fts_expr]
        if not can_casual:
            where_clauses.append("m.private = 0")
        if clean_type in ("image", "video", "audio"):
            where_clauses.append("m.media_type = ?")
            params.append(clean_type)

        rows = conn.execute(
            f"""
            SELECT m.*, f.segmented_text, bm25(media_fts) AS bm25_rank
            FROM media_fts f
            JOIN media_assets m ON m.id = f.media_row_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY bm25(media_fts) ASC
            LIMIT 40
            """,
            params,
        ).fetchall()
        if not rows:
            return {"hits": [], "total_chars": 0, "truncated": False}

        half_life = max(1.0, float(config.memory.media.half_life_days or 120.0))
        today = dt.date.today()
        raw_bm25_vals = [max(0.0, -float(r["bm25_rank"])) for r in rows]
        max_bm25 = max(raw_bm25_vals) if raw_bm25_vals else 0.0
        denom_tokens = max(1, min(len(active_tokens), 6))

        scored: list[dict[str, Any]] = []
        for idx, row in enumerate(rows):
            seg_set = set(str(row["segmented_text"] or "").split())
            hit_toks = [t for t in active_tokens if t in seg_set]
            if not hit_toks:
                continue
            coverage = min(1.0, len(hit_toks) / denom_tokens)
            bm25_norm = (raw_bm25_vals[idx] / max_bm25) if max_bm25 > 0.0 else (1.0 / (idx + 1))
            relevance = 0.65 * coverage + 0.35 * bm25_norm
            cdate = _parse_date(str(row["created"]))
            age_days = max(0, (today - cdate).days) if cdate is not None else 0
            decay = float(2.0 ** (-age_days / half_life))
            score = round(relevance * decay, 4)
            if score < eff_min_score:
                continue
            scored.append(_row_to_hit(row, score))

    scored.sort(key=lambda item: (item["score"], item["created"]), reverse=True)
    final_hits: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False
    for hit in scored[:eff_k]:
        cost = len(hit["title"]) + len(hit["reason"]) + len(hit["visual_summary"]) + 40
        if final_hits and total_chars + cost > eff_max_chars:
            truncated = True
            break
        final_hits.append(hit)
        total_chars += cost

    return {
        "hits": final_hits,
        "total_chars": total_chars,
        "truncated": truncated,
    }
