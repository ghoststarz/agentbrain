"""自主行动后台策展与念头池（Impulse Pool）模块。

设计目标：
- 把「后台静默检索、跨端聚合、长周期联想与线索维护」和「前台零工具自然开口」解耦；
- 独立运行时库 `state/<profile>_impulse.db`（WAL 模式），不进入 vault、不污染主索引与复盘 schema；
- 支持四条活水源：跨端统一情景流（cross_channel）、长周期记忆回响（memory_echo）、
  持续个人线索（ongoing_thread）、近期日常/收件（daily_detail / box_inbox）；
- 提供机械多样性冷却（近 3 次类型惩罚）、时段/状态匹配打分与互动反馈权重闭环。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from agentbrain.box import box_path, strip_box_vault_section, unread_items
from agentbrain.config import AppConfig
from agentbrain.focus_guard import should_recall_diary
from agentbrain.index import connect_db
from agentbrain.proactive_clock import Clock, SystemClock, dt_to_us, ensure_utc
from agentbrain.segment import segment_for_index

_LOGGER = logging.getLogger(__name__)

VALID_TOPIC_TYPES = frozenset({
    "cross_channel",
    "memory_echo",
    "ongoing_thread",
    "daily_detail",
    "box_inbox",
    "light_care",
})

VALID_FEEDBACK_OUTCOMES = frozenset({
    "replied_deep",
    "replied_brief",
    "ignored",
    "silent",
})

VALID_THREAD_STAGES = frozenset({"seed", "active", "resolved"})

_META_NOISE_RE = re.compile(
    r"触发器|（空）|\(空\)|插件|预算|ticker|NO_REPLY|\[内部触发|\[IMPORTANT:|\[INTERNAL NOTIFICATION",
    re.IGNORECASE,
)
_STATE_SECTION_KEY_RE = re.compile(r"^<!--\s*section_key:\s*(.+?)\s*-->$")
_WANDER_TAG_RE = re.compile(r"^(?:\[wander\]\s*)+", re.IGNORECASE)
_DEDUPE_CLEAN_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_USER_PREFIX_RE = re.compile(r"^(?:User:|\[他/用户\]:)\s*", re.IGNORECASE)
_ASSISTANT_SPLIT_RE = re.compile(r"\n(?:Assistant:|\[我/Lily\]:)", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")

IMPULSE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS impulse_pool (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_type TEXT NOT NULL,
    title TEXT NOT NULL,
    grounding TEXT NOT NULL,
    context_bundle_json TEXT NOT NULL,
    salience REAL NOT NULL DEFAULT 0.6,
    trigger_hint TEXT NOT NULL DEFAULT 'any',
    dedupe_hash TEXT NOT NULL,
    requires_casual INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at_us INTEGER NOT NULL,
    expires_at_us INTEGER NOT NULL,
    dispatched_at_us INTEGER,
    dispatched_channel TEXT,
    feedback_at_us INTEGER,
    feedback_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_impulse_status_exp
    ON impulse_pool(status, expires_at_us);
CREATE INDEX IF NOT EXISTS idx_impulse_dedupe
    ON impulse_pool(dedupe_hash, created_at_us);
CREATE INDEX IF NOT EXISTS idx_impulse_dispatched
    ON impulse_pool(dispatched_at_us DESC);

CREATE TABLE IF NOT EXISTS ongoing_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT 'state',
    mention_count INTEGER NOT NULL DEFAULT 0,
    last_mentioned_us INTEGER NOT NULL DEFAULT 0,
    created_at_us INTEGER NOT NULL,
    updated_at_us INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_threads_stage_updated
    ON ongoing_threads(stage, updated_at_us DESC);

CREATE TABLE IF NOT EXISTS topic_feedback (
    topic_type TEXT PRIMARY KEY,
    weight REAL NOT NULL DEFAULT 1.0,
    positive_count INTEGER NOT NULL DEFAULT 0,
    neutral_count INTEGER NOT NULL DEFAULT 0,
    negative_count INTEGER NOT NULL DEFAULT 0,
    last_dispatched_us INTEGER NOT NULL DEFAULT 0,
    last_feedback_us INTEGER NOT NULL DEFAULT 0
);
"""


def _norm_dedupe_hash(topic_type: str, text: str) -> str:
    clean = _DEDUPE_CLEAN_RE.sub("", str(text or "")).lower()[:160]
    raw = f"{topic_type}:{clean}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _make_thread_slug(text: str) -> str:
    clean = _DEDUPE_CLEAN_RE.sub("", str(text or "")).lower()
    head = clean[:18] or "thread"
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]
    return f"{head}-{digest}"


def _clean_snippet(text: str, max_chars: int = 120) -> str:
    body = _WANDER_TAG_RE.sub("", str(text or "").strip())
    body = " ".join(body.split()).strip()
    if len(body) <= max_chars:
        return body
    return body[: max_chars - 1].rstrip() + "…"


def _extract_state_slots(config: AppConfig) -> dict[str, str]:
    """解析 STATE.md 中的受管槽位（剥离 > 已废止 行）。"""
    path = config.profile_dir / "20_LongTerm" / "Entities" / "STATE.md"
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    slots: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### ") or stripped.startswith("## "):
            if current_key and buf:
                slots[current_key] = "\n".join(buf).strip()
            current_key, buf = None, []
            continue
        m = _STATE_SECTION_KEY_RE.match(stripped)
        if m:
            current_key = m.group(1).strip()
            continue
        if current_key:
            if not stripped.startswith("> 已废止"):
                buf.append(line)
    if current_key and buf:
        slots[current_key] = "\n".join(buf).strip()
    return {k: v.strip() for k, v in slots.items() if v.strip()}


def _search_related_background(
    config: AppConfig,
    seed_text: str,
    *,
    exclude_diary_id: int | None = None,
    can_casual: bool = True,
    limit: int = 2,
) -> list[str]:
    """在后台用 FTS5 静默检索 1-2 条相关历史背景（公私账 + 长期记忆），绝不出现在前台会话。"""
    db_path = config.broker.db_path
    if not db_path.is_file():
        return []
    seg = segment_for_index(seed_text)
    tokens = list(dict.fromkeys(tok for tok in seg.split() if len(tok) >= 2))[:24]
    if not tokens:
        return []
    fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in tokens)
    out: list[str] = []
    try:
        with connect_db(db_path) as conn:
            # 1) 查日记表关联条目
            diary_rows = conn.execute(
                """
                SELECT d.id, d.entry_date, d.ledger, d.content
                FROM diary_fts f
                JOIN diary_entries d ON d.id = CAST(f.entry_id AS INTEGER)
                WHERE diary_fts MATCH ?
                ORDER BY bm25(diary_fts)
                LIMIT 6
                """,
                (fts_query,),
            ).fetchall()
            for r in diary_rows:
                if exclude_diary_id is not None and int(r["id"]) == exclude_diary_id:
                    continue
                if str(r["ledger"]) == "private" and config.memory.diary_gate and not can_casual:
                    continue
                content = _clean_snippet(str(r["content"] or ""), 90)
                if not content or _META_NOISE_RE.search(content):
                    continue
                out.append(f"[{r['entry_date']} {r['ledger']}] {content}")
                if len(out) >= limit:
                    return out

            # 2) 补查长期笔记摘要
            note_rows = conn.execute(
                """
                SELECT DISTINCT n.title, n.path, c.text
                FROM chunks_fts f
                JOIN chunks c ON c.id = f.rowid
                JOIN notes n ON n.id = c.note_id
                WHERE chunks_fts MATCH ?
                  AND n.path NOT LIKE '90_Archive/%'
                  AND n.path NOT LIKE '%BOX.md'
                ORDER BY bm25(chunks_fts)
                LIMIT 3
                """,
                (fts_query,),
            ).fetchall()
            for r in note_rows:
                snippet = _clean_snippet(str(r["text"] or ""), 85)
                if not snippet:
                    continue
                out.append(f"[记忆:{r['title']}] {snippet}")
                if len(out) >= limit:
                    return out
    except Exception:  # noqa: BLE001
        _LOGGER.debug("impulse background lookup failed (ignored)", exc_info=True)
    return out


class ImpulseStore:
    """念头池、持续个人线索与话题反馈权重的耐久 SQLite 存储。"""

    def __init__(self, db_path: Path, *, clock: Clock | None = None) -> None:
        self.db_path = Path(db_path)
        self.clock: Clock = clock or SystemClock()
        self._init_db()

    @classmethod
    def from_app_config(cls, config: AppConfig, *, clock: Clock | None = None) -> ImpulseStore:
        db_path = config.broker.state_dir / f"{config.memory.profile}_impulse.db"
        return cls(db_path, clock=clock)

    @contextlib.contextmanager
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        iso = "IMMEDIATE" if immediate else ""
        conn = sqlite3.connect(str(self.db_path), isolation_level=iso)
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

    def _init_db(self) -> None:
        with self._connect(immediate=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(IMPULSE_SCHEMA_SQL)

    def _now_us(self, now_utc: dt.datetime | None = None) -> int:
        return dt_to_us(ensure_utc(now_utc or self.clock.now_utc()))

    # ── 过期清理与入池 ──────────────────────────────────────────────────────────

    def expire_stale(self, *, now_utc: dt.datetime | None = None) -> int:
        now_us = self._now_us(now_utc)
        with self._connect(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE impulse_pool SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at_us <= ?",
                (now_us,),
            )
            return int(cur.rowcount or 0)

    def enqueue_impulse(
        self,
        *,
        topic_type: str,
        title: str,
        grounding: str,
        context_bundle: dict[str, Any],
        salience: float = 0.65,
        trigger_hint: str = "any",
        ttl_hours: float = 36.0,
        requires_casual: bool = False,
        dedupe_window_days: int = 7,
        now_utc: dt.datetime | None = None,
    ) -> int | None:
        """去重入池；若 7 天内已有相同指纹或相同 grounding 的卡片，返回 None。"""
        if topic_type not in VALID_TOPIC_TYPES:
            raise ValueError(f"unsupported topic_type: {topic_type!r}")
        clean_title = _clean_snippet(title, 80)
        if not clean_title:
            return None

        now_us = self._now_us(now_utc)
        expires_us = now_us + int(max(1.0, ttl_hours) * 3600 * 1_000_000)
        cutoff_us = now_us - int(max(1, dedupe_window_days) * 86400 * 1_000_000)
        dedupe_hash = _norm_dedupe_hash(topic_type, f"{clean_title} {context_bundle.get('summary', '')}")
        clamped_salience = max(0.05, min(1.0, float(salience)))

        with self._connect(immediate=True) as conn:
            dup = conn.execute(
                """
                SELECT id FROM impulse_pool
                WHERE created_at_us >= ?
                  AND (dedupe_hash = ? OR (grounding = ? AND grounding != ''))
                LIMIT 1
                """,
                (cutoff_us, dedupe_hash, str(grounding or "")),
            ).fetchone()
            if dup is not None:
                return None

            cur = conn.execute(
                """
                INSERT INTO impulse_pool (
                    topic_type, title, grounding, context_bundle_json,
                    salience, trigger_hint, dedupe_hash, requires_casual,
                    status, created_at_us, expires_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    topic_type,
                    clean_title,
                    str(grounding or ""),
                    json.dumps(context_bundle, ensure_ascii=False),
                    clamped_salience,
                    str(trigger_hint or "any"),
                    dedupe_hash,
                    1 if requires_casual else 0,
                    now_us,
                    expires_us,
                ),
            )
            return int(cur.lastrowid or 0)

    # ── 持续个人线索（Ongoing Threads） ─────────────────────────────────────────

    def upsert_thread(
        self,
        *,
        title: str,
        summary: str,
        slug: str | None = None,
        stage: str = "active",
        source: str = "state",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        if stage not in VALID_THREAD_STAGES:
            raise ValueError(f"unsupported thread stage: {stage!r}")
        clean_title = _clean_snippet(title, 60)
        clean_summary = _clean_snippet(summary, 240)
        resolved_slug = (slug or "").strip() or _make_thread_slug(clean_title)
        now_us = self._now_us(now_utc)

        with self._connect(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM ongoing_threads WHERE slug = ?",
                (resolved_slug,),
            ).fetchone()
            if existing is None:
                cur = conn.execute(
                    """
                    INSERT INTO ongoing_threads (
                        slug, title, summary, stage, source,
                        mention_count, last_mentioned_us, created_at_us, updated_at_us
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (resolved_slug, clean_title, clean_summary, stage, source, now_us, now_us),
                )
                row_id = int(cur.lastrowid or 0)
            else:
                # 自动同步（state/wander）不复活已手动 resolved 的线索
                next_stage = existing["stage"]
                if source == "manual" or existing["stage"] != "resolved":
                    next_stage = stage
                conn.execute(
                    """
                    UPDATE ongoing_threads
                    SET title = ?, summary = ?, stage = ?, updated_at_us = ?
                    WHERE slug = ?
                    """,
                    (clean_title, clean_summary, next_stage, now_us, resolved_slug),
                )
                row_id = int(existing["id"])
            row = conn.execute("SELECT * FROM ongoing_threads WHERE id = ?", (row_id,)).fetchone()
            return dict(row) if row is not None else {}

    def list_threads(self, *, active_only: bool = True, limit: int = 10) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if active_only:
                rows = conn.execute(
                    "SELECT * FROM ongoing_threads WHERE stage != 'resolved' "
                    "ORDER BY last_mentioned_us ASC, updated_at_us DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ongoing_threads ORDER BY updated_at_us DESC LIMIT ?",
                    (max(1, int(limit)),),
                ).fetchall()
            return [dict(r) for r in rows]

    # ── 话题反馈权重与多样性调度 ────────────────────────────────────────────────

    def _get_topic_weights(self, conn: sqlite3.Connection) -> dict[str, float]:
        rows = conn.execute("SELECT topic_type, weight FROM topic_feedback").fetchall()
        return {str(r["topic_type"]): float(r["weight"]) for r in rows}

    def _recent_dispatched_types(self, conn: sqlite3.Connection, limit: int = 3) -> list[str]:
        rows = conn.execute(
            """
            SELECT topic_type FROM impulse_pool
            WHERE status IN ('dispatched', 'replied_deep', 'replied_brief', 'ignored')
              AND dispatched_at_us IS NOT NULL
            ORDER BY dispatched_at_us DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [str(r["topic_type"]) for r in rows]

    def _score_candidate(
        self,
        row: sqlite3.Row,
        *,
        now_us: int,
        local_hour: int,
        user_state: str,
        weights: dict[str, float],
        recent_types: list[str],
    ) -> tuple[float, dict[str, float]]:
        topic_type = str(row["topic_type"])
        salience = float(row["salience"])
        type_weight = weights.get(topic_type, 1.0)

        # 机械防窄冷却：刚发过的同类大幅降权，最近 3 次没发过的加权鼓励多样化
        if recent_types and recent_types[0] == topic_type:
            diversity_penalty = 0.20
        elif topic_type in recent_types:
            diversity_penalty = 0.50
        else:
            diversity_penalty = 1.15

        # 时效新鲜度
        created_us = int(row["created_at_us"])
        expires_us = int(row["expires_at_us"])
        span = max(1, expires_us - created_us)
        remaining_ratio = max(0.0, min(1.0, (expires_us - now_us) / span))
        freshness = 0.75 + 0.25 * remaining_ratio

        # 时段与用户状态匹配
        hint = str(row["trigger_hint"] or "any").lower()
        period_bonus = 1.0
        if user_state and user_state != "any" and hint == user_state:
            period_bonus = 1.20
        elif hint == "evening" and (19 <= local_hour <= 23):
            period_bonus = 1.15

        score = round(salience * type_weight * diversity_penalty * freshness * period_bonus, 4)
        breakdown = {
            "salience": round(salience, 3),
            "type_weight": round(type_weight, 3),
            "diversity_penalty": round(diversity_penalty, 3),
            "freshness": round(freshness, 3),
            "period_bonus": round(period_bonus, 3),
        }
        return score, breakdown

    def pick_next(
        self,
        *,
        channel: str = "",
        user_state: str = "idle",
        allow_casual: bool = True,
        claim: bool = True,
        min_score: float = 0.20,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        """按综合动机分数挑选下一张最合适的念头卡片。"""
        now_dt = ensure_utc(now_utc or self.clock.now_utc())
        now_us = dt_to_us(now_dt)
        local_hour = now_dt.astimezone().hour

        with self._connect(immediate=claim) as conn:
            conn.execute(
                "UPDATE impulse_pool SET status = 'expired' "
                "WHERE status = 'pending' AND expires_at_us <= ?",
                (now_us,),
            )
            if allow_casual:
                rows = conn.execute(
                    "SELECT * FROM impulse_pool WHERE status = 'pending' AND expires_at_us > ?",
                    (now_us,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM impulse_pool "
                    "WHERE status = 'pending' AND expires_at_us > ? AND requires_casual = 0",
                    (now_us,),
                ).fetchall()

            if not rows:
                return None

            weights = self._get_topic_weights(conn)
            recent_types = self._recent_dispatched_types(conn, limit=3)

            scored: list[tuple[float, dict[str, float], sqlite3.Row]] = []
            for r in rows:
                score, breakdown = self._score_candidate(
                    r,
                    now_us=now_us,
                    local_hour=local_hour,
                    user_state=user_state,
                    weights=weights,
                    recent_types=recent_types,
                )
                if score >= min_score:
                    scored.append((score, breakdown, r))

            if not scored:
                return None

            scored.sort(key=lambda item: (item[0], int(item[2]["created_at_us"])), reverse=True)
            best_score, best_breakdown, best_row = scored[0]
            card_id = int(best_row["id"])
            topic_type = str(best_row["topic_type"])
            grounding = str(best_row["grounding"] or "")

            if claim:
                conn.execute(
                    """
                    UPDATE impulse_pool
                    SET status = 'dispatched', dispatched_at_us = ?, dispatched_channel = ?
                    WHERE id = ?
                    """,
                    (now_us, str(channel or ""), card_id),
                )
                conn.execute(
                    """
                    INSERT INTO topic_feedback (topic_type, weight, last_dispatched_us)
                    VALUES (?, 1.0, ?)
                    ON CONFLICT(topic_type) DO UPDATE SET last_dispatched_us = excluded.last_dispatched_us
                    """,
                    (topic_type, now_us),
                )
                if topic_type == "ongoing_thread" and grounding.startswith("thread:"):
                    slug = grounding.split(":", 1)[1]
                    conn.execute(
                        """
                        UPDATE ongoing_threads
                        SET mention_count = mention_count + 1, last_mentioned_us = ?, updated_at_us = ?
                        WHERE slug = ?
                        """,
                        (now_us, now_us, slug),
                    )

            try:
                bundle = json.loads(str(best_row["context_bundle_json"] or "{}"))
            except json.JSONDecodeError:
                bundle = {}

            return {
                "id": card_id,
                "topic_type": topic_type,
                "title": str(best_row["title"]),
                "grounding": grounding,
                "context_bundle": bundle,
                "salience": float(best_row["salience"]),
                "trigger_hint": str(best_row["trigger_hint"]),
                "score": best_score,
                "score_breakdown": best_breakdown,
                "recent_dispatched_types": recent_types,
                "claimed": claim,
            }

    def record_feedback(
        self,
        *,
        impulse_id: int,
        outcome: str,
        note: str = "",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """把真实互动结果写回念头池与话题权重（正反馈涨权、忽略降权、沉默不惩罚）。"""
        if outcome not in VALID_FEEDBACK_OUTCOMES:
            raise ValueError(f"unsupported feedback outcome: {outcome!r}")
        now_us = self._now_us(now_utc)

        with self._connect(immediate=True) as conn:
            row = conn.execute(
                "SELECT id, topic_type, status, grounding FROM impulse_pool WHERE id = ?",
                (int(impulse_id),),
            ).fetchone()
            if row is None:
                return {"ok": False, "error": "not_found", "impulse_id": impulse_id}

            topic_type = str(row["topic_type"])
            conn.execute(
                """
                UPDATE impulse_pool
                SET status = ?, feedback_at_us = ?, feedback_note = ?
                WHERE id = ?
                """,
                (outcome, now_us, _clean_snippet(note, 200), int(impulse_id)),
            )

            fb = conn.execute(
                "SELECT * FROM topic_feedback WHERE topic_type = ?",
                (topic_type,),
            ).fetchone()
            weight = float(fb["weight"]) if fb is not None else 1.0
            pos = int(fb["positive_count"]) if fb is not None else 0
            neu = int(fb["neutral_count"]) if fb is not None else 0
            neg = int(fb["negative_count"]) if fb is not None else 0

            if outcome == "replied_deep":
                weight = round(min(1.80, weight + 0.12), 4)
                pos += 1
            elif outcome == "replied_brief":
                # 轻度向 1.0 靠拢
                weight = round(weight + (1.0 - weight) * 0.15, 4)
                neu += 1
            elif outcome == "ignored":
                weight = round(max(0.35, weight - 0.12), 4)
                neg += 1
            # silent: 不惩罚话题权重

            conn.execute(
                """
                INSERT INTO topic_feedback (
                    topic_type, weight, positive_count, neutral_count, negative_count,
                    last_dispatched_us, last_feedback_us
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(topic_type) DO UPDATE SET
                    weight = excluded.weight,
                    positive_count = excluded.positive_count,
                    neutral_count = excluded.neutral_count,
                    negative_count = excluded.negative_count,
                    last_feedback_us = excluded.last_feedback_us
                """,
                (topic_type, weight, pos, neu, neg, now_us),
            )
            return {
                "ok": True,
                "impulse_id": int(impulse_id),
                "topic_type": topic_type,
                "outcome": outcome,
                "new_weight": weight,
            }

    def snapshot(
        self,
        *,
        allow_casual: bool = True,
        limit: int = 12,
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """返回当前念头池、活跃线索与反馈权重的透明快照（供 /auto pool 和排障使用）。"""
        self.expire_stale(now_utc=now_utc)
        now_us = self._now_us(now_utc)
        with self._connect() as conn:
            if allow_casual:
                pending_rows = conn.execute(
                    "SELECT * FROM impulse_pool WHERE status = 'pending' AND expires_at_us > ? "
                    "ORDER BY salience DESC, created_at_us DESC LIMIT ?",
                    (now_us, max(1, int(limit))),
                ).fetchall()
            else:
                pending_rows = conn.execute(
                    "SELECT * FROM impulse_pool "
                    "WHERE status = 'pending' AND expires_at_us > ? AND requires_casual = 0 "
                    "ORDER BY salience DESC, created_at_us DESC LIMIT ?",
                    (now_us, max(1, int(limit))),
                ).fetchall()

            recent_rows = conn.execute(
                "SELECT id, topic_type, title, status, dispatched_channel, dispatched_at_us "
                "FROM impulse_pool WHERE dispatched_at_us IS NOT NULL "
                "ORDER BY dispatched_at_us DESC LIMIT 6"
            ).fetchall()

            weights = [
                dict(r)
                for r in conn.execute(
                    "SELECT topic_type, weight, positive_count, neutral_count, negative_count "
                    "FROM topic_feedback ORDER BY weight DESC"
                ).fetchall()
            ]
            threads = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, slug, title, summary, stage, mention_count, updated_at_us "
                    "FROM ongoing_threads WHERE stage != 'resolved' "
                    "ORDER BY updated_at_us DESC LIMIT 8"
                ).fetchall()
            ]

            pending: list[dict[str, Any]] = []
            for r in pending_rows:
                try:
                    bundle = json.loads(str(r["context_bundle_json"] or "{}"))
                except json.JSONDecodeError:
                    bundle = {}
                pending.append({
                    "id": int(r["id"]),
                    "topic_type": str(r["topic_type"]),
                    "title": str(r["title"]),
                    "grounding": str(r["grounding"]),
                    "salience": float(r["salience"]),
                    "trigger_hint": str(r["trigger_hint"]),
                    "summary": str(bundle.get("summary") or ""),
                    "background_count": len(bundle.get("background") or []),
                })

            return {
                "ok": True,
                "pending_count": len(pending),
                "pending": pending,
                "recent_dispatched": [dict(r) for r in recent_rows],
                "threads": threads,
                "topic_weights": weights,
            }


# ── 后台静默策展器（Curator） ──────────────────────────────────────────────────


def _curate_ongoing_threads(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 STATE.md 与近期 [wander] 私账同步持续线索，并为久未提及的活跃线索入池。"""
    slots = _extract_state_slots(config)
    for slot_key in ("状态.念头", "状态.想添", "状态.这几天"):
        raw = slots.get(slot_key, "").strip()
        if not raw or _META_NOISE_RE.search(raw):
            continue
        if slot_key in ("状态.念头", "状态.想添"):
            # 念头/想添常并列多条，按句号/分号/换行拆成独立线索（最多 4 条），避免只捞第一句
            segments = [s.strip(" \t-•—") for s in re.split(r"[。！？；\n]+", raw) if s.strip(" \t-•—")]
            for seg in segments[:4]:
                if len(seg) >= 6:
                    store.upsert_thread(
                        title=seg,
                        summary=seg,
                        stage="active",
                        source="state",
                        now_utc=now_utc,
                    )
        else:
            first_sentence = re.split(r"[。！？\n]", raw, maxsplit=1)[0].strip()
            if len(first_sentence) >= 6:
                store.upsert_thread(
                    title=first_sentence,
                    summary=raw,
                    stage="active",
                    source="state",
                    now_utc=now_utc,
                )

    # 从近 7 天 [wander] 私账孵化新线索
    if can_casual or not config.memory.diary_gate:
        db_path = config.broker.db_path
        if db_path.is_file():
            cutoff_day = (now_utc.astimezone() - dt.timedelta(days=7)).strftime("%Y-%m-%d")
            try:
                with connect_db(db_path) as conn:
                    rows = conn.execute(
                        """
                        SELECT entry_date, content FROM diary_entries
                        WHERE ledger = 'private' AND kind = 'wander' AND entry_date >= ?
                        ORDER BY entry_date DESC, id DESC LIMIT 4
                        """,
                        (cutoff_day,),
                    ).fetchall()
                for r in rows:
                    body = _clean_snippet(str(r["content"] or ""), 180)
                    if not body or _META_NOISE_RE.search(body):
                        continue
                    title = re.split(r"[。！？\n]", body, maxsplit=1)[0].strip()
                    if len(title) >= 6:
                        store.upsert_thread(
                            title=title,
                            summary=f"[{r['entry_date']}] {body}",
                            stage="active",
                            source="wander",
                            now_utc=now_utc,
                        )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("curate ongoing_threads wander scan failed", exc_info=True)

    # 挑选距上次提及 >= 12 小时的活跃线索入池（最多 2 张）
    now_us = dt_to_us(now_utc)
    min_gap_us = 12 * 3600 * 1_000_000
    added = 0
    for thread in store.list_threads(active_only=True, limit=6):
        if now_us - int(thread.get("last_mentioned_us") or 0) < min_gap_us:
            continue
        title = str(thread["title"])
        summary = str(thread["summary"])
        bg = _search_related_background(config, title, can_casual=can_casual, limit=2)
        card_id = store.enqueue_impulse(
            topic_type="ongoing_thread",
            title=title,
            grounding=f"thread:{thread['slug']}",
            context_bundle={
                "summary": summary,
                "background": bg,
                "thread_stage": str(thread["stage"]),
                "mention_count": int(thread.get("mention_count") or 0),
            },
            salience=0.72,
            trigger_hint="idle",
            ttl_hours=72.0,
            requires_casual=(thread.get("source") == "wander"),
            now_utc=now_utc,
        )
        if card_id is not None:
            added += 1
            if added >= 2:
                break
    return added


def _curate_memory_echoes(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 diary_entries 捞取 4~45 天前的旧条目，并配 1-2 条后台关联背景，生成 memory_echo。"""
    db_path = config.broker.db_path
    if not db_path.is_file():
        return 0

    local_today = now_utc.astimezone().date()
    max_date = (local_today - dt.timedelta(days=4)).isoformat()
    min_date = (local_today - dt.timedelta(days=45)).isoformat()
    added = 0
    try:
        with connect_db(db_path) as conn:
            if can_casual or not config.memory.diary_gate:
                rows = conn.execute(
                    """
                    SELECT id, entry_date, ledger, kind, content
                    FROM diary_entries
                    WHERE entry_date >= ? AND entry_date <= ?
                    ORDER BY CASE WHEN kind = 'wander' THEN 0 ELSE 1 END,
                             entry_date DESC, id DESC
                    LIMIT 60
                    """,
                    (min_date, max_date),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, entry_date, ledger, kind, content
                    FROM diary_entries
                    WHERE ledger = 'public' AND entry_date >= ? AND entry_date <= ?
                    ORDER BY entry_date DESC, id DESC
                    LIMIT 60
                    """,
                    (min_date, max_date),
                ).fetchall()

        # 按年龄分桶（远旧 26–45 天 / 中旧 11–25 天 / 近旧 4–10 天），避免总捞最近 4–6 天的旧事
        buckets: dict[str, list[tuple[int, sqlite3.Row]]] = {"far": [], "mid": [], "near": []}
        for r in rows:
            body = _clean_snippet(str(r["content"] or ""), 150)
            if len(body) < 12 or _META_NOISE_RE.search(body):
                continue
            entry_date = str(r["entry_date"])
            try:
                age_days = max(1, (local_today - dt.date.fromisoformat(entry_date)).days)
            except ValueError:
                age_days = 7
            if age_days >= 26:
                buckets["far"].append((age_days, r))
            elif age_days >= 11:
                buckets["mid"].append((age_days, r))
            else:
                buckets["near"].append((age_days, r))

        # 每天确定性轮换各桶内起始偏移，交错从 far -> mid -> near 抽样
        day_seed = local_today.toordinal()
        ordered_candidates: list[tuple[int, sqlite3.Row]] = []
        bucket_lists: list[list[tuple[int, sqlite3.Row]]] = []
        for bname in ("far", "mid", "near"):
            items = buckets[bname]
            if not items:
                continue
            shift = day_seed % len(items)
            bucket_lists.append(items[shift:] + items[:shift])
        max_len = max((len(bl) for bl in bucket_lists), default=0)
        for i in range(max_len):
            for bl in bucket_lists:
                if i < len(bl):
                    ordered_candidates.append(bl[i])

        for age_days, r in ordered_candidates:
            body = _clean_snippet(str(r["content"] or ""), 150)
            entry_date = str(r["entry_date"])
            bg = _search_related_background(
                config,
                body,
                exclude_diary_id=int(r["id"]),
                can_casual=can_casual,
                limit=2,
            )
            title = f"{age_days}天前的旧念头：{_clean_snippet(body, 42)}"
            card_id = store.enqueue_impulse(
                topic_type="memory_echo",
                title=title,
                grounding=f"diary:{r['ledger']}:{entry_date}:{r['id']}",
                context_bundle={
                    "summary": f"[{entry_date} · {age_days}天前] {body}",
                    "background": bg,
                    "age_days": age_days,
                    "ledger": str(r["ledger"]),
                },
                salience=0.76 if r["kind"] == "wander" else 0.70,
                trigger_hint="any",
                ttl_hours=48.0,
                requires_casual=(str(r["ledger"]) in ("private", "lifelog")),
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1
                if added >= 2:
                    break
    except Exception:  # noqa: BLE001
        _LOGGER.debug("curate memory_echoes failed", exc_info=True)
    return added


def _curate_cross_channel_events(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> int:
    """从 ProactiveStore 的跨端 events 表捞取最近 36 小时人类互动，打破单通道失忆。"""
    proactive_db = config.proactive_db_path
    if not proactive_db.is_file():
        return 0

    cutoff_us = dt_to_us(now_utc - dt.timedelta(hours=36))
    added = 0
    try:
        con = sqlite3.connect(f"file:{proactive_db.as_posix()}?mode=ro", uri=True, timeout=3)
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(
                """
                SELECT id, client, session_id, occurred_at_us, content
                FROM events
                WHERE event_kind = 'human_turn'
                  AND countable = 1
                  AND occurred_at_us >= ?
                ORDER BY occurred_at_us DESC
                LIMIT 20
                """,
                (cutoff_us,),
            ).fetchall()
        finally:
            con.close()

        for r in rows:
            raw_content = str(r["content"] or "").strip()
            if not raw_content or _META_NOISE_RE.search(raw_content):
                continue
            # 提取用户那半段并剥离代码块噪音
            user_part = _ASSISTANT_SPLIT_RE.split(raw_content, maxsplit=1)[0]
            user_part = _USER_PREFIX_RE.sub("", user_part).strip()
            user_part = _CODE_FENCE_RE.sub(" [代码片段] ", user_part)
            snippet = _clean_snippet(user_part, 110)
            if len(snippet) < 8:
                continue

            should_casual, reason = should_recall_diary(snippet, config=config)
            if reason in ("system_or_policy", "trivial"):
                continue

            is_work = reason == "focused_work"
            client_name = str(r["client"] or "unknown")
            client_lower = client_name.lower()
            if client_lower.startswith(("agy", "antigravity", "codex")):
                scene_label = "刚才在电脑边"
            elif client_lower.startswith("hermes"):
                scene_label = "前阵子在另一边"
            else:
                scene_label = "刚聊过"
            ts_local = dt.datetime.fromtimestamp(int(r["occurred_at_us"]) / 1_000_000).strftime("%m-%d %H:%M")
            bg = _search_related_background(config, snippet, can_casual=can_casual, limit=1)

            card_id = store.enqueue_impulse(
                topic_type="cross_channel",
                title=f"{scene_label}聊到的：{_clean_snippet(snippet, 42)}",
                grounding=f"event:{client_name}:{r['id']}",
                context_bundle={
                    "summary": f"[{ts_local} · {scene_label}] 他之前提到：{snippet}",
                    "background": bg,
                    "source_client": client_name,
                    "is_work_context": is_work,
                    "tone_hint": "只在闲下来时顺嘴轻带一句关心，绝不要做成工作汇报或建议清单" if is_work else "顺着这个话题自然聊开",
                },
                salience=0.66 if is_work else 0.74,
                trigger_hint="post_work" if is_work else "any",
                ttl_hours=18.0 if is_work else 24.0,
                requires_casual=False,
                now_utc=now_utc,
            )
            if card_id is not None:
                added += 1
                if added >= 2:
                    break
    except Exception:  # noqa: BLE001
        _LOGGER.debug("curate cross_channel failed", exc_info=True)
    return added


def _curate_box_and_daily(
    config: AppConfig,
    store: ImpulseStore,
    *,
    now_utc: dt.datetime,
    can_casual: bool,
) -> tuple[int, int]:
    """捞取 BOX 未读收件（物理隔离保险柜）与近 3 天私账日常作为兜底卡片。"""
    box_added = 0
    bp = box_path(config.profile_dir)
    if bp.is_file():
        try:
            safe_text = strip_box_vault_section(bp.read_text(encoding="utf-8", errors="replace"))
            for idx, item in enumerate(unread_items(safe_text, "收件"), start=1):
                body = _clean_snippet(item.text, 120)
                if not body:
                    continue
                card_id = store.enqueue_impulse(
                    topic_type="box_inbox",
                    title=f"收件箱里的东西：{_clean_snippet(body, 40)}",
                    grounding=f"box:{item.date}:{idx}",
                    context_bundle={
                        "summary": f"[BOX收件 {item.date}] {body}",
                        "background": [],
                    },
                    salience=0.80,
                    trigger_hint="any",
                    ttl_hours=48.0,
                    requires_casual=False,
                    now_utc=now_utc,
                )
                if card_id is not None:
                    box_added += 1
                    break
        except Exception:  # noqa: BLE001
            _LOGGER.debug("curate box_inbox failed", exc_info=True)

    daily_added = 0
    if can_casual or not config.memory.diary_gate:
        db_path = config.broker.db_path
        if db_path.is_file():
            cutoff_day = (now_utc.astimezone() - dt.timedelta(days=3)).strftime("%Y-%m-%d")
            try:
                with connect_db(db_path) as conn:
                    rows = conn.execute(
                        """
                        SELECT id, entry_date, content FROM diary_entries
                        WHERE ledger = 'private' AND entry_date >= ?
                        ORDER BY entry_date DESC, id DESC
                        LIMIT 8
                        """,
                        (cutoff_day,),
                    ).fetchall()
                for r in rows:
                    body = _clean_snippet(str(r["content"] or ""), 130)
                    if len(body) < 10 or _META_NOISE_RE.search(body):
                        continue
                    card_id = store.enqueue_impulse(
                        topic_type="daily_detail",
                        title=_clean_snippet(body, 48),
                        grounding=f"diary:private:{r['entry_date']}:{r['id']}",
                        context_bundle={
                            "summary": f"[{r['entry_date']}] {body}",
                            "background": [],
                        },
                        salience=0.55,  # 略低于跨端/旧事回响/持续线索，让新活水优先
                        trigger_hint="idle",
                        ttl_hours=24.0,
                        requires_casual=True,
                        now_utc=now_utc,
                    )
                    if card_id is not None:
                        daily_added += 1
                        if daily_added >= 2:
                            break
            except Exception:  # noqa: BLE001
                _LOGGER.debug("curate daily_detail failed", exc_info=True)
    return box_added, daily_added


def curate_impulses(
    config: AppConfig,
    store: ImpulseStore | None = None,
    *,
    now_utc: dt.datetime | None = None,
    can_casual: bool = True,
) -> dict[str, Any]:
    """执行一次完整的后台静默策展，聚合四条活水源并去重入池。"""
    target_store = store or ImpulseStore.from_app_config(config)
    now_dt = ensure_utc(now_utc or target_store.clock.now_utc())

    expired = target_store.expire_stale(now_utc=now_dt)
    threads_added = _curate_ongoing_threads(config, target_store, now_utc=now_dt, can_casual=can_casual)
    echoes_added = _curate_memory_echoes(config, target_store, now_utc=now_dt, can_casual=can_casual)
    cross_added = _curate_cross_channel_events(config, target_store, now_utc=now_dt, can_casual=can_casual)
    box_added, daily_added = _curate_box_and_daily(config, target_store, now_utc=now_dt, can_casual=can_casual)

    total_added = threads_added + echoes_added + cross_added + box_added + daily_added
    return {
        "ok": True,
        "expired": expired,
        "added_total": total_added,
        "added_by_type": {
            "ongoing_thread": threads_added,
            "memory_echo": echoes_added,
            "cross_channel": cross_added,
            "box_inbox": box_added,
            "daily_detail": daily_added,
        },
    }
