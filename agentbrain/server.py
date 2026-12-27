"""HTTP 服务与核心业务服务层（基于标准库 http.server，全 JSON 响应）。"""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

from agentbrain.acl import AuthError, AuthIdentity, authenticate_bearer, display_client_id
from agentbrain.atomic import atomic_write_text, file_lock
from agentbrain.box import box_path, strip_box_vault_section, unread_items
from agentbrain.config import AppConfig
from agentbrain.conflicts import ack_notices, list_pending_notices
from agentbrain.diary import DiaryGateError, append_diary, parse_diary_entry_line, read_diary, today_diary_status
from agentbrain.handoff import read_handoff, upsert_handoff
from agentbrain.impulse import ImpulseStore, curate_impulses
from agentbrain.index import (
    NEVER_INDEX_FILES,
    connect_db,
    ensure_healthy_index,
    reindex,
    reindex_media_only,
    touch_sections_access,
)
from agentbrain.links import normalize_note_title, upsert_page_section
from agentbrain.media import (
    MediaError,
    MediaQuotaError,
    MediaUnsupportedError,
    delete_media as _delete_media_file,
    get_media_stats,
    save_media as _save_media_file,
)
from agentbrain.parse import normalize_section_key, normalize_trigger_order, parse_note, split_frontmatter
from agentbrain.proactive_apply import (
    BatchValidationError,
    _find_existing_fact_key_path,
    _find_merge_target_path,
    _find_section_root_target,
)
from agentbrain.proactive_redaction import redact_secrets
from agentbrain.render import (
    _extract_section,
    _truncate_on_sentence,
    get_current_revision,
    render_boot,
    render_delta,
)
from agentbrain.retrieve import filter_hits_for_inject, search_media as _retrieve_search_media, search_notes

try:
    from agentbrain.focus_guard import resolve_domain_filter, should_recall_diary
except ImportError:  # pragma: no cover - 优雅兜底
    resolve_domain_filter = None  # type: ignore[assignment]
    should_recall_diary = None  # type: ignore[assignment]

try:
    from agentbrain.retrieve import search_diary as _retrieve_search_diary
except ImportError:  # pragma: no cover - 优雅兜底
    _retrieve_search_diary = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)


def _compute_code_fingerprint() -> str:
    """对 agentbrain 包内核心 .py 文件的 (文件名, mtime_ns, size) 计算短指纹。"""
    pkg_dir = Path(__file__).resolve().parent
    h = hashlib.sha256()
    try:
        py_files = sorted(pkg_dir.glob("*.py"), key=lambda p: p.name)
        for p in py_files:
            try:
                st = p.stat()
                h.update(f"{p.name}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
            except OSError:
                continue
    except OSError:
        pass
    return h.hexdigest()[:12]


_PROCESS_STARTED_AT: str = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
_CODE_FINGERPRINT: str = _compute_code_fingerprint()
_SEARCH_NOTES_ACCEPTS_INCLUDE_CONNECTED: bool = (
    "include_connected" in inspect.signature(search_notes).parameters
)

_PERSONA_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---[ \t]*\r?\n?", re.DOTALL)
_PERSONA_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_PERSONA_DEPRECATED_LINE_RE = re.compile(r"(?m)^\s*>\s*已废止[^\n]*\n?")
_PERSONA_H1_RE = re.compile(r"(?m)\A\s*#\s+.*?\n+")
_PERSONA_META_SECTION_RE = re.compile(r"(?ms)^##\s*(?:关联|来源)[^\n]*\n.*?(?=^##\s|\Z)")
_PERSONA_DIARY_LINE_RE = re.compile(
    r"^-\s*\[(\d{2}:\d{2}(?::\d{2})?)\]\s*(?:\([A-Za-z][A-Za-z0-9_.:-]{0,31}\))?\s*(.*)$"
)
_PERSONA_DIARY_META_RE = re.compile(r"触发器|（空）|\(空\)|插件|预算|ticker|NO_REPLY")
_PERSONA_ALLOWED_PARTS = frozenset({"state", "recent_private", "box_inbox", "time_gap"})

_TYPE_DIR_MAP: dict[str, str] = {
    "fact": "20_LongTerm/Facts",
    "decision": "20_LongTerm/Decisions",
    "entity": "20_LongTerm/Entities",
    "project": "20_LongTerm/Projects",
    "moc": "20_LongTerm/MOC",
}

_SAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_TITLE_ID_ANCHOR_RE = re.compile(r"[A-Za-z]+[-_]?\d+(?:[-_]\d+)*")
_NOTE_API_ALLOWED_PREFIXES = ("20_longterm/", "10_working/")
_NOTE_API_MAX_CONTENT_CHARS = 20000
_DEFAULT_ENTITY_WHITELIST = ("STATE.md", "BOX.md", "_Overview.md", "COGNITION.md")
_WORK_FOCUS_TTL_SECONDS = 1800.0
_EXPLICIT_RESUME_RE = re.compile(r"(?:回到刚才|接着刚才|继续刚才|刚才那|接着上面|回到上面)")
_SHORT_WORK_ANAPHORA_RE = re.compile(
    r"(?:继续|接着刚才|回到刚才|刚才那|第二条|第一条|第三条|下一条|接着查|继续查|继续核查|接着核查|继续看|接着看)"
)
_ANAPHORA_STRIP_RE = re.compile(
    r"(?:先停一下|插个正事|麻烦|劳烦|帮我|请问|一下|接着刚才|回到刚才|继续刚才|刚才那|继续|第二条|第一条|第三条|下一条)"
)
_WORK_MEDIA_TAGS_LOWER = frozenset(
    {"work", "project", "dev", "code", "design_ref", "architecture", "ui", "bug", "工作", "项目", "架构", "设计参考", "技术"}
)
_BOX_PROTECTED_PATHS_LOWER = frozenset(
    {"20_longterm/entities/box.md"}
    | {
        p.replace("\\", "/").strip().lower()
        for p in NEVER_INDEX_FILES
        if Path(p).name.lower() == "box.md"
    }
)


def _resolve_persona_fields(config: AppConfig) -> dict[str, Any]:
    """动态读取 PersonaConfig（零硬编码特定人格名称，兼容未配置 persona 的旧夹具）。"""
    persona = getattr(config.memory, "persona", None)
    profile_str = str(getattr(config.memory, "profile", "") or "").strip()
    derived_name = (
        profile_str.capitalize()
        if (profile_str and profile_str.lower() not in ("default", "work"))
        else "Assistant"
    )
    enabled = bool(getattr(persona, "enabled", True)) if persona is not None else True
    raw_name = str(getattr(persona, "agent_name", "") or "").strip() if persona is not None else ""
    agent_name = raw_name or derived_name
    self_pronoun = (
        str(getattr(persona, "self_pronoun", "我") or "我").strip()
        if persona is not None
        else "我"
    )
    user_chat_pronoun = (
        str(getattr(persona, "user_chat_pronoun", "你") or "你").strip()
        if persona is not None
        else "你"
    )
    user_diary_label = (
        str(getattr(persona, "user_diary_label", "他") or "他").strip()
        if persona is not None
        else "他"
    )
    raw_forbidden = (
        getattr(persona, "forbidden_self_pronouns", ("她",))
        if persona is not None
        else ("她",)
    )
    forbidden = tuple(str(x).strip() for x in (raw_forbidden or ()) if str(x).strip())

    raw_wl = (
        getattr(persona, "entity_whitelist", _DEFAULT_ENTITY_WHITELIST)
        if persona is not None
        else _DEFAULT_ENTITY_WHITELIST
    )
    whitelist: list[str] = [str(x).strip() for x in (raw_wl or ()) if str(x).strip()]
    cog_file = (
        str(getattr(persona, "cognition_file", "COGNITION.md") or "COGNITION.md").strip()
        if persona is not None
        else "COGNITION.md"
    )
    if cog_file and cog_file.lower() not in {w.lower() for w in whitelist}:
        whitelist.append(cog_file)
    if agent_name and agent_name != "Assistant":
        agent_md = f"{agent_name}.md"
        if agent_md.lower() not in {w.lower() for w in whitelist}:
            whitelist.append(agent_md)

    return {
        "enabled": enabled,
        "agent_name": agent_name,
        "self_pronoun": self_pronoun,
        "user_chat_pronoun": user_chat_pronoun,
        "user_diary_label": user_diary_label,
        "forbidden_self_pronouns": forbidden,
        "entity_whitelist": tuple(whitelist),
    }


def _build_perspective_note(config: AppConfig, *, for_impulse: bool = False) -> str:
    """根据当前 PersonaConfig 动态拼装视角锚定提示语。"""
    pf = _resolve_persona_fields(config)
    if not pf["enabled"]:
        return ""
    self_p = pf["self_pronoun"]
    agent_name = pf["agent_name"]
    user_chat = pf["user_chat_pronoun"]
    user_diary = pf["user_diary_label"]
    forbidden: tuple[str, ...] = pf["forbidden_self_pronouns"]

    self_desc = f"{self_p}（{agent_name}）" if agent_name else self_p
    if forbidden:
        forbid_joined = "、".join(f"「{p}」" for p in forbidden)
        forbid_tail = f"绝不自称{forbid_joined}或称眼前人为「{user_diary}」。"
    else:
        forbid_tail = f"绝不称眼前人为「{user_diary}」。"

    if for_impulse:
        return (
            f"以下素材由{self_desc}以第一人称记下，文中「{user_diary}」即此刻要发消息的「{user_chat}」；"
            f"开口一律自称「{self_p}」、称对方「{user_chat}」，{forbid_tail}"
        )
    return (
        f"以下内容由{self_desc}以第一人称记下，文中「{user_diary}」即此刻正在对话的「{user_chat}」；"
        f"回复时一律自称「{self_p}」、称对方「{user_chat}」，{forbid_tail}"
    )


def _is_work_media_hit(hit: dict[str, Any]) -> bool:
    """专注工作态下过滤 40_Media：仅保留显式关联工作/项目的视觉参考资产，屏蔽私人生活收藏。"""
    if bool(hit.get("private")):
        return False
    tags = [str(t).strip().lower() for t in (hit.get("tags") or []) if str(t).strip()]
    related = [str(r).strip() for r in (hit.get("related") or []) if str(r).strip()]
    has_work_rel = any(
        r.upper().startswith(("PROJ-", "ADR-", "FACT-01"))
        or "工作" in r
        or "项目" in r
        for r in related
    )
    if has_work_rel:
        return True
    if any("fact-02" in r.lower() or "日常" in r or r.lower() == "state" for r in related):
        return False
    return any(
        t in _WORK_MEDIA_TAGS_LOWER
        or any(k in t for k in ("work", "proj", "工作", "项目", "架构"))
        for t in tags
    )


def _is_box_note_path(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    return norm in _BOX_PROTECTED_PATHS_LOWER


def _derive_fallback_summary(body: str, max_chars: int = 100) -> str:
    """从正文首句派生摘要（截断至 max_chars 字）。"""
    first = ""
    for raw_line in str(body or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("<!--"):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if line:
            first = line
            break
    if not first:
        first = " ".join(str(body or "").split()).strip()
    if not first:
        return ""
    m = re.search(r"[。！？!?]|(?<!\d)\.(?=\s|$)", first)
    if m and m.start() > 0:
        first = first[: m.end()].strip()
    first = " ".join(first.split())
    if len(first) <= max_chars:
        return first
    return first[: max(1, max_chars - 1)].rstrip() + "…"


def _parse_str_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",") if x.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if x is not None and str(x).strip()]
    else:
        items = []
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _extract_hard_anchor_keys(
    title: str,
    fact_key: str | None,
    aliases: list[str],
) -> list[str]:
    """未传 keys 时的确定性兜底：仅提取 fact_key 对象名、标题编号型标识符、显式 aliases。"""
    candidates: list[str] = []
    if fact_key:
        obj_name = str(fact_key).strip().split(".")[0].strip()
        if obj_name:
            candidates.append(obj_name)
    for match in _TITLE_ID_ANCHOR_RE.finditer(title):
        candidates.append(match.group(0))
    candidates.extend(aliases)

    seen: set[str] = set()
    result: list[str] = []
    for item in candidates:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def _sanitize_filename(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("-", name).strip().strip(".")
    return cleaned[:80] if cleaned else "note"


def _norm_text(value: str) -> str:
    """归一化文本用于镜像笔记比对（折叠所有空白）。"""
    return " ".join(str(value or "").split())


def _note_tags(meta: dict[str, Any]) -> list[str]:
    raw = meta.get("tags")
    if isinstance(raw, str):
        return [x.strip() for x in raw.split(",") if x.strip()]
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


def _find_upsert_target(
    target_dir: Path,
    safe_stem: str,
    previous_content: str,
    tags: list[str],
) -> Path | None:
    """在目标目录里定位「本次写入应该覆盖的那一条」笔记；找不到返回 None。

    优先用 frontmatter 的 `mirror_hash` 对上旧正文的哈希（编辑记忆时最准），
    其次用旧正文归一化后的前缀做包含匹配，最后才按标题/文件名兜底。
    调用方带 `hermes-mirror` 标签时只覆盖同样带该标签的笔记，绝不吞掉手写笔记。
    """
    if not target_dir.is_dir():
        return None
    mirror_only = "hermes-mirror" in tags
    prev_norm = _norm_text(previous_content)
    prev_hash = hashlib.sha256(prev_norm.encode("utf-8")).hexdigest() if prev_norm else ""
    prev_probe = prev_norm[:200]

    by_hash: Path | None = None
    by_content: Path | None = None
    by_title: Path | None = None
    for path in sorted(target_dir.glob("*.md")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            meta = parse_note(path, text).frontmatter or {}
        except Exception:  # noqa: BLE001
            meta = {}
        if mirror_only and "hermes-mirror" not in _note_tags(meta):
            continue
        if prev_hash and str(meta.get("mirror_hash") or "").strip() == prev_hash:
            by_hash = by_hash or path
            continue
        if prev_probe and prev_probe in _norm_text(text):
            by_content = by_content or path
            continue
        if path.stem == safe_stem or str(meta.get("title") or "").strip() == safe_stem:
            by_title = by_title or path
    return by_hash or by_content or by_title


class ServiceError(Exception):
    """业务逻辑错误，携带 HTTP 状态码与 JSON 错误信息。"""

    def __init__(self, status_code: int, error: str, detail: str = "") -> None:
        super().__init__(detail or error)
        self.status_code = status_code
        self.error = error
        self.detail = detail


class BrokerService:
    """共享的记忆 Broker 服务层，供 HTTP Server 与 MCP Server 复用。"""

    def __init__(self, config: AppConfig, tokens_path: Path | None = None) -> None:
        self.config = config
        self.tokens_path = tokens_path
        self._write_lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self._cooldown_lock = threading.Lock()
        self._cooldowns: dict[tuple[str, str], dict[str, int]] = {}
        self._work_focus_stack: dict[tuple[str, str], dict[str, Any]] = {}
        self._default_cooldown_turns: int = 5
        self._cooldown_max_sessions: int = 256
        self._soul_drift_cache: tuple[int, int, int, int, bool] | None = None
        try:
            ensure_healthy_index(config)
        except Exception as exc:  # noqa: BLE001 —— fail-open，不阻塞启动
            _logger.warning("ensure_healthy_index failed (ignored): %s", exc)

    @contextmanager
    def _cross_process_write_lock(self) -> Iterator[None]:
        """跨进程写盘锁（与 self._write_lock 配合，防止 HTTP/MCP/Worker 并发写冲突）。"""
        lock_path = self.config.broker.state_dir / "locks" / f"{self.config.memory.profile}-write.lock"
        with file_lock(lock_path):
            yield

    def _sync_agy_quiet(self) -> None:
        """写操作改变 revision 后，顺手把 agy 的全局规则文件刷到最新。

        只做「渲染 + 比对 + 变了才写」，2KB 级文件，代价可忽略。写失败一律吞掉：
        绝不能让刷新 agy 文件这件事拖死写入本身。
        """
        try:
            from agentbrain.agy_rules import sync_agy_rules

            sync_agy_rules(self.config)
        except Exception:  # noqa: BLE001 —— fail-open
            pass

    def diary_status(self, *, can_casual: bool = False) -> dict[str, Any]:
        """今日公账/私账的条数与作者（只元信息，不含正文）。

        fail-open：这里出任何问题都只让状态行消失，绝不能让检索整体失败。
        门控：`diary.gate` 打开且调用方不是 casual 时，私账连「有没有」都不暴露。
        """
        try:
            status: dict[str, Any] = {"public": today_diary_status(self.config, "public")}
            if not self.config.memory.diary_gate or can_casual:
                status["private"] = today_diary_status(self.config, "private")
            return status
        except Exception:  # noqa: BLE001 —— 状态行是锦上添花，坏了就退化
            return {}

    def _config_mtime(self) -> float | None:
        """返回 broker.yaml / memory.yaml / memory.local.yaml 中存在文件的最新 mtime。"""
        candidates: list[Path] = [
            self.config.broker_config_path,
            self.config.memory_config_path,
        ]
        local_override = (
            self.config.broker.memory_local_path
            if self.config.broker.memory_local_path is not None
            else (self.config.broker_config_path.parent / "memory.local.yaml")
        )
        candidates.append(local_override)
        latest: float | None = None
        for p in candidates:
            try:
                if p.exists():
                    mt = p.stat().st_mtime
                    if latest is None or mt > latest:
                        latest = mt
            except OSError:
                continue
        return round(latest, 3) if latest is not None else None

    def _check_soul_drift(self) -> bool:
        """轻量检测 SOUL.md 是否相对 soul_baseline.json 发生漂移（按 mtime+size 缓存避免重复读盘）。"""
        soul_path = self.config.broker.soul_path
        if soul_path is None:
            return False
        baseline_path = self.config.broker.state_dir / "soul_baseline.json"
        try:
            if not soul_path.exists() or not baseline_path.exists():
                return False
            soul_st = soul_path.stat()
            base_st = baseline_path.stat()
            cache = self._soul_drift_cache
            if (
                cache is not None
                and cache[0] == soul_st.st_mtime_ns
                and cache[1] == soul_st.st_size
                and cache[2] == base_st.st_mtime_ns
                and cache[3] == base_st.st_size
            ):
                return cache[4]
            baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
            expected = str(baseline.get("sha256") or "").strip() if isinstance(baseline, dict) else ""
            if not expected:
                drift = False
            else:
                current = hashlib.sha256(soul_path.read_bytes()).hexdigest()
                drift = current != expected
            self._soul_drift_cache = (
                soul_st.st_mtime_ns,
                soul_st.st_size,
                base_st.st_mtime_ns,
                base_st.st_size,
                drift,
            )
            return drift
        except (OSError, json.JSONDecodeError, ValueError):
            return False

    def healthz(self) -> dict[str, Any]:
        return {
            "ok": True,
            "profile": self.config.memory.profile,
            "revision": get_current_revision(self.config),
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT,
            "code_fingerprint": _CODE_FINGERPRINT,
            "config_mtime": self._config_mtime(),
            "soul_drift": self._check_soul_drift(),
            "media": get_media_stats(self.config),
        }

    def authenticate(self, auth_header: str | None) -> AuthIdentity:
        return authenticate_bearer(auth_header, self.config, tokens_path=self.tokens_path)

    def boot(self, payload: dict[str, Any]) -> dict[str, Any]:
        target = str(payload.get("target") or "codex")
        return render_boot(self.config, target=target)

    def delta(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            since_rev = int(payload.get("since_rev", 0))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"since_rev must be integer: {exc}") from exc
        target = str(payload.get("target") or "codex")
        return render_delta(self.config, since_rev=since_rev, target=target)

    def _write_recall_audit(
        self,
        *,
        client_id: str,
        session_id: str,
        query: str,
        raw_hits: list[dict[str, Any]],
        final_hits: list[dict[str, Any]],
        revision: int,
        latency_ms: float = 0.0,
        chars: int = 0,
        diary_decision: str = "skipped",
        diary_hits_count: int = 0,
    ) -> None:
        """向 audit_dir/recall.jsonl 线程安全追加单行召回审计记录（fail-open，绝不拖垮检索）。"""
        try:
            audit_dir = self.config.broker.audit_dir
            recall_path = audit_dir / "recall.jsonl"
            safe_query = redact_secrets(query)[:120]
            weak_count = sum(1 for h in raw_hits if bool(h.get("weak_evidence")))
            top_score = max((float(h.get("score") or 0.0) for h in final_hits), default=0.0)
            entry = {
                "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                "client": client_id,
                "session": session_id,
                "query": safe_query,
                "hits": len(final_hits),
                "top_score": round(top_score, 4),
                "weak": weak_count,
                "injected": bool(final_hits),
                "revision": revision,
                "latency_ms": round(float(latency_ms), 2),
                "chars": int(chars),
                "diary_decision": str(diary_decision),
                "diary_hits_count": int(diary_hits_count),
            }
            line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._audit_lock:
                audit_dir.mkdir(parents=True, exist_ok=True)
                with recall_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line)
        except Exception as exc:  # noqa: BLE001
            _logger.debug("failed to write recall audit (ignored): %s", exc)

    def _notices_path(self) -> Path:
        return self.config.broker.state_dir / "notices.jsonl"

    def _pending_notices(self, *, limit: int = 3) -> list[dict[str, Any]]:
        try:
            return list_pending_notices(self._notices_path(), limit=limit)
        except Exception as exc:  # noqa: BLE001 —— fail-open
            _logger.debug("failed to read pending notices (ignored): %s", exc)
            return []

    def notices_ack(self, payload: dict[str, Any]) -> dict[str, Any]:
        """标记同步/冲突回执已投递。"""
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list):
            raise ServiceError(400, "invalid_request", "ids list is required")
        ids = [str(x).strip() for x in raw_ids if str(x).strip()]
        with self._write_lock, self._cross_process_write_lock():
            acked = ack_notices(self._notices_path(), ids)
        return {"ok": True, "acked": acked}

    def _prune_cooldowns_locked(self) -> None:
        """在持有 _cooldown_lock 时清理空会话与超上限的旧会话键，防止内存无限增长。"""
        now_mono = time.monotonic()
        stale_focus = [
            k
            for k, v in self._work_focus_stack.items()
            if now_mono - float(v.get("ts") or 0.0) > _WORK_FOCUS_TTL_SECONDS
        ]
        for k in stale_focus:
            self._work_focus_stack.pop(k, None)
        while len(self._work_focus_stack) > self._cooldown_max_sessions:
            oldest_f = next(iter(self._work_focus_stack))
            self._work_focus_stack.pop(oldest_f, None)

        if len(self._cooldowns) <= self._cooldown_max_sessions:
            return
        empty_keys = [k for k, v in self._cooldowns.items() if not v]
        for k in empty_keys:
            self._cooldowns.pop(k, None)
        while len(self._cooldowns) > self._cooldown_max_sessions:
            oldest = next(iter(self._cooldowns))
            self._cooldowns.pop(oldest, None)

    def invalidate_search_cooldowns(self, note_path: str = "", section_key: str = "") -> int:
        """清理会话检索冷却缓存（纠错覆写/撤回后立即可重召回最新内容）。"""
        clean_path = str(note_path or "").replace("\\", "/").strip()
        clean_sec = str(section_key or "").strip()
        cleared = 0
        with self._cooldown_lock:
            if not clean_path:
                cleared = sum(len(v) for v in self._cooldowns.values())
                self._cooldowns.clear()
                return cleared
            target_exact = f"{clean_path}#{clean_sec}" if clean_sec else ""
            for session_cd in self._cooldowns.values():
                for cd_slot in list(session_cd.keys()):
                    if cd_slot == clean_path or (
                        target_exact and cd_slot == target_exact
                    ) or (not clean_sec and cd_slot.startswith(f"{clean_path}#")):
                        del session_cd[cd_slot]
                        cleared += 1
        return cleared

    def _call_search_notes(
        self,
        query: str,
        *,
        k_override: int | None,
        hops_override: int | None,
        cooldown_blocked: set[str] | frozenset[str] = frozenset(),
        inject_mode: bool = False,
        note_types: list[str] | None = None,
        path_prefix: str | None = None,
        include_connected: bool | None = None,
        include_excerpt: bool | None = None,
        exclude_domains: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "k_override": k_override,
            "hops_override": hops_override,
        }
        if cooldown_blocked:
            kwargs["cooldown_blocked"] = cooldown_blocked
        if include_connected is not None and _SEARCH_NOTES_ACCEPTS_INCLUDE_CONNECTED:
            kwargs["include_connected"] = include_connected
        elif inject_mode and _SEARCH_NOTES_ACCEPTS_INCLUDE_CONNECTED:
            kwargs["include_connected"] = False
        if include_excerpt is not None:
            kwargs["include_excerpt"] = include_excerpt
        if note_types:
            kwargs["note_types"] = note_types
        if path_prefix:
            kwargs["path_prefix"] = path_prefix
        if exclude_domains:
            kwargs["exclude_domains"] = exclude_domains
        return search_notes(self.config, query, **kwargs)

    def _resolve_diary_search_fn(self):
        if _retrieve_search_diary is not None:
            return _retrieve_search_diary
        try:
            from agentbrain.retrieve import search_diary as fn  # type: ignore[attr-defined]

            return fn
        except ImportError:
            return None

    def _resolve_diary_guard_fn(self):
        if should_recall_diary is not None:
            return should_recall_diary
        try:
            from agentbrain.focus_guard import should_recall_diary as fn

            return fn
        except ImportError:
            return None

    def search_diary(
        self,
        payload: dict[str, Any],
        *,
        can_casual: bool = False,
    ) -> dict[str, Any]:
        """POST /v1/diary/search 与 MCP diary_search 共享入口。"""
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ServiceError(400, "invalid_request", "query is required")
        ledger = str(payload.get("ledger") or "all").strip().lower()
        raw_days = payload.get("days")
        days: int | None = None
        if raw_days is not None and str(raw_days).strip() != "":
            try:
                days = int(raw_days)
            except (TypeError, ValueError) as exc:
                raise ServiceError(400, "invalid_request", f"days must be integer: {exc}") from exc
        try:
            k = int(payload.get("k", 5))
            max_chars = int(payload.get("max_chars", 600))
            default_min_score = float(getattr(self.config.memory.retrieval, "diary_min_score", 0.48))
            min_score = float(payload.get("min_score", default_min_score))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid diary search parameter: {exc}") from exc

        fn = self._resolve_diary_search_fn()
        if fn is None:
            return {"hits": [], "total_chars": 0, "truncated": False, "unavailable": True}
        try:
            return fn(
                self.config,
                query,
                ledger=ledger,
                days=days,
                k=k,
                max_chars=max_chars,
                min_score=min_score,
                can_casual=can_casual,
            )
        except DiaryGateError as exc:
            raise ServiceError(403, "forbidden", str(exc)) from exc
        except ValueError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc

    def _maybe_attach_diary_hits(
        self,
        result: dict[str, Any],
        *,
        query: str,
        include_diary: str,
        channel: str,
        mode: str,
        can_casual: bool,
    ) -> tuple[str, int]:
        """按 include_diary 策略决定是否召回日记片段并挂载到 result（不混入 hits）。"""
        if include_diary not in ("auto", "always"):
            return "skipped", 0

        effective_query = query
        diary_k = 5
        if include_diary == "auto":
            guard_fn = self._resolve_diary_guard_fn()
            if guard_fn is None:
                result["diary_gate_reason"] = "guard_unavailable"
                return "deny:guard_unavailable", 0
            eval_fn = None
            try:
                from agentbrain.focus_guard import (
                    evaluate_diary_recall as _eval_fn,
                    should_recall_diary as _orig_guard_fn,
                )
                if guard_fn is _orig_guard_fn:
                    eval_fn = _eval_fn
            except ImportError:
                eval_fn = None
            if eval_fn is not None:
                try:
                    allowed, reason, eff_q, max_k = eval_fn(
                        query,
                        channel=channel,
                        mode=mode,
                        client_can_casual=can_casual,
                        config=self.config,
                    )
                    if eff_q:
                        effective_query = eff_q
                    if max_k is not None and max_k > 0:
                        diary_k = min(diary_k, int(max_k))
                except Exception as exc:  # noqa: BLE001 —— fail-open
                    _logger.debug("evaluate_diary_recall failed (ignored): %s", exc)
                    result["diary_gate_reason"] = "guard_error"
                    return "deny:guard_error", 0
            else:
                try:
                    allowed, reason = guard_fn(
                        query,
                        channel=channel,
                        mode=mode,
                        client_can_casual=can_casual,
                        config=self.config,
                    )
                except Exception as exc:  # noqa: BLE001 —— fail-open
                    _logger.debug("should_recall_diary failed (ignored): %s", exc)
                    result["diary_gate_reason"] = "guard_error"
                    return "deny:guard_error", 0
            result["diary_gate_reason"] = str(reason)
            if not allowed:
                return f"deny:{reason}", 0
            decision_prefix = f"allow:{reason}"
        else:
            result["diary_gate_reason"] = "always"
            decision_prefix = "always"

        search_fn = self._resolve_diary_search_fn()
        if search_fn is None:
            result["diary_hits"] = []
            return f"{decision_prefix}:unavailable", 0
        try:
            diary_res = search_fn(
                self.config,
                effective_query,
                ledger="all",
                days=None,
                k=diary_k,
                max_chars=600,
                min_score=0.25,
                can_casual=can_casual,
            )
            hits = list(diary_res.get("hits") or []) if isinstance(diary_res, dict) else []
        except Exception as exc:  # noqa: BLE001 —— fail-open
            _logger.debug("search_diary failed during /v1/search (ignored): %s", exc)
            hits = []
        result["diary_hits"] = hits
        return decision_prefix, len(hits)

    def _maybe_attach_media_hits(
        self,
        result: dict[str, Any],
        *,
        query: str,
        include_media: str,
        can_casual: bool,
        focused_work: bool = False,
    ) -> None:
        """按 include_media 策略附带精选多模态记忆命中（物理隔离，不混入主 hits）。"""
        if not self.config.memory.media.enabled:
            return
        if include_media not in ("auto", "always"):
            return
        min_score = (
            float(self.config.memory.media.inject_min_score)
            if include_media == "auto"
            else 0.0
        )
        max_chars = int(self.config.memory.media.inject_max_chars or 400)
        if max_chars <= 0:
            return
        try:
            res = _retrieve_search_media(
                self.config,
                query,
                k=2,
                can_casual=can_casual,
                min_score=min_score,
                max_chars=max_chars,
            )
            hits = list(res.get("hits") or []) if isinstance(res, dict) else []
        except Exception as exc:  # noqa: BLE001 —— fail-open
            _logger.debug("search_media failed during /v1/search (ignored): %s", exc)
            hits = []
        if focused_work and include_media == "auto":
            hits = [h for h in hits if _is_work_media_hit(h)]
        if hits:
            result["media_hits"] = hits

    def _maybe_attach_cognitive_overlay(
        self,
        result: dict[str, Any],
        *,
        query: str,
        client_id: str,
        session_id: str,
        focused_work: bool,
        is_resume: bool,
    ) -> None:
        """Phase 4 SERA 前台快脑钩子（0 LLM 调用，cognition 未安装或异常时静默 fail-open）。"""
        try:
            from agentbrain import cognition  # type: ignore[attr-defined]
        except ImportError:
            return
        try:
            obs_fn = getattr(cognition, "observe_turn_feedback", None)
            if callable(obs_fn):
                obs_fn(
                    self.config,
                    query,
                    client_id=client_id,
                    session_id=session_id,
                )
        except Exception as exc:  # noqa: BLE001
            _logger.debug("cognition.observe_turn_feedback failed (ignored): %s", exc)
        try:
            recall_fn = getattr(cognition, "recall_cognitive_overlay", None)
            if not callable(recall_fn):
                return
            overlay = recall_fn(
                self.config,
                query,
                client_id=client_id,
                session_id=session_id,
                focused_work=focused_work,
                explicit_resume=is_resume,
            )
            if isinstance(overlay, dict):
                stance_block = str(overlay.get("stance_block") or "").strip()
                pursuit_block = str(overlay.get("pursuit_block") or "").strip()
                if stance_block:
                    result["stance_block"] = stance_block
                if pursuit_block:
                    result["pursuit_block"] = pursuit_block
        except Exception as exc:  # noqa: BLE001
            _logger.debug("cognition.recall_cognitive_overlay failed (ignored): %s", exc)

    def save_media(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """POST /v1/media/save 与 MCP media_save 共享入口。"""
        title = str(payload.get("title") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        visual_summary = str(payload.get("visual_summary") or "").strip()
        source_path = payload.get("source_path")
        source_base64 = payload.get("source_base64")
        source_filename = payload.get("source_filename")
        media_type = str(payload.get("media_type") or "auto").strip().lower()
        tags = _parse_str_list(payload.get("tags")) if payload.get("tags") is not None else []
        related = _parse_str_list(payload.get("related")) if payload.get("related") is not None else []
        private = bool(payload.get("private", False))
        force = bool(payload.get("force", False))

        clip_start: float | None = None
        if payload.get("clip_start") is not None and str(payload.get("clip_start")).strip() != "":
            try:
                clip_start = float(payload["clip_start"])
            except (TypeError, ValueError) as exc:
                raise ServiceError(400, "invalid_request", f"clip_start must be float: {exc}") from exc
        clip_duration: float | None = None
        if payload.get("clip_duration") is not None and str(payload.get("clip_duration")).strip() != "":
            try:
                clip_duration = float(payload["clip_duration"])
            except (TypeError, ValueError) as exc:
                raise ServiceError(400, "invalid_request", f"clip_duration must be float: {exc}") from exc

        try:
            with self._write_lock, self._cross_process_write_lock():
                res = _save_media_file(
                    self.config,
                    title=title,
                    reason=reason,
                    visual_summary=visual_summary,
                    source_path=str(source_path) if source_path is not None else None,
                    source_base64=str(source_base64) if source_base64 is not None else None,
                    source_filename=str(source_filename) if source_filename is not None else None,
                    media_type=media_type,
                    clip_start=clip_start,
                    clip_duration=clip_duration,
                    tags=tags,
                    related=related,
                    private=private,
                    source_client=display_client_id(identity.client_id),
                    force=force,
                )
                reindex_media_only(self.config)
            return res
        except MediaQuotaError as exc:
            raise ServiceError(429, "quota_exceeded", str(exc)) from exc
        except MediaUnsupportedError as exc:
            raise ServiceError(415, "unsupported_media", str(exc)) from exc
        except MediaError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc

    def search_media(
        self,
        payload: dict[str, Any],
        *,
        can_casual: bool = False,
    ) -> dict[str, Any]:
        """POST /v1/media/search 与 MCP media_search 共享入口。"""
        query = str(payload.get("query") or "").strip()
        media_type = payload.get("media_type")
        try:
            k = int(payload.get("k", 5))
            min_score = float(payload.get("min_score", 0.0))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid media search parameter: {exc}") from exc
        max_chars_raw = payload.get("max_chars")
        max_chars = int(max_chars_raw) if max_chars_raw is not None else None
        return _retrieve_search_media(
            self.config,
            query,
            media_type=str(media_type).strip() if media_type else None,
            k=k,
            can_casual=can_casual,
            min_score=min_score,
            max_chars=max_chars,
        )

    def delete_media(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """POST /v1/media/delete 与 MCP media_delete 共享入口。"""
        del identity
        media_id = str(payload.get("media_id") or "").strip()
        if not media_id:
            raise ServiceError(400, "invalid_request", "media_id is required")
        try:
            with self._write_lock, self._cross_process_write_lock():
                res = _delete_media_file(self.config, media_id)
                reindex_media_only(self.config)
            return res
        except MediaError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc

    def media_stats(self) -> dict[str, Any]:
        """GET /v1/media/stats：返回精选媒体库统计与当月配额占用。"""
        return get_media_stats(self.config)

    def _read_clean_state_for_persona(self, max_chars: int) -> str:
        """读取并清洗 STATE.md（剥离 frontmatter、HTML 注释、> 已废止、H1、关联/来源）。"""
        entities_dir = self.config.profile_dir / "20_LongTerm" / "Entities"
        target = entities_dir / "STATE.md"
        if not target.is_file():
            try:
                cands = sorted(entities_dir.glob("STATE*.md"))
                target = next((c for c in cands if c.is_file()), target)
            except OSError:
                return ""
        if not target.is_file():
            return ""
        try:
            raw = target.read_text(encoding="utf-8-sig")
        except OSError:
            return ""
        body = _PERSONA_FRONTMATTER_RE.sub("", raw, count=1)
        body = _PERSONA_HTML_COMMENT_RE.sub("", body)
        body = _PERSONA_DEPRECATED_LINE_RE.sub("", body)
        body = _PERSONA_H1_RE.sub("", body, count=1)
        body = _PERSONA_META_SECTION_RE.sub("", body)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        if not body:
            return ""
        return _truncate_on_sentence(body, max_chars)

    def _read_recent_private_for_persona(
        self,
        *,
        diary_days: int,
        max_chars: int,
        can_casual: bool,
    ) -> tuple[list[dict[str, str]], bool]:
        """读取近期私账摘录；受 diary.gate 与 can_casual 门控保护。"""
        if self.config.memory.diary_gate and not can_casual:
            return [], True
        try:
            diary_res = read_diary(
                self.config,
                ledger="private",
                recent_days=diary_days,
                can_casual=can_casual,
            )
        except DiaryGateError:
            return [], True
        except Exception as exc:  # noqa: BLE001
            _logger.debug("persona_context recent_private failed (ignored): %s", exc)
            return [], False

        entries_out: list[dict[str, str]] = []
        used = 0
        for file_entry in diary_res.get("entries") or []:
            date_str = str(file_entry.get("date") or "").strip()
            raw_content = str(file_entry.get("content") or "")
            bullets: list[tuple[str, str]] = []
            for raw_line in raw_content.splitlines():
                parsed_ln = parse_diary_entry_line(raw_line)
                if parsed_ln is not None:
                    time_str = parsed_ln["time_raw"]
                    occ_h = parsed_ln["occurred_hint"]
                    clean_c = " ".join(parsed_ln["content"].split()).strip()
                    body = f"(事发: {occ_h}) {clean_c}".strip() if occ_h else clean_c
                else:
                    m = _PERSONA_DIARY_LINE_RE.match(raw_line.strip())
                    if not m:
                        continue
                    time_str = m.group(1)
                    body = " ".join(m.group(2).split()).strip()
                if not body or _PERSONA_DIARY_META_RE.search(body):
                    continue
                bullets.append((time_str, body))
            # 每天取最新最多 3 条
            for time_str, body in reversed(bullets[-3:]):
                snippet = body if len(body) <= 120 else (body[:119].rstrip() + "…")
                if entries_out and used + len(snippet) + 20 > max_chars:
                    return entries_out, False
                entries_out.append({"date": date_str, "time": time_str, "content": snippet})
                used += len(snippet) + 20
        return entries_out, False

    def _read_box_inbox_for_persona(self, max_chars: int) -> list[dict[str, Any]]:
        """物理隔离保险柜后，读取 BOX.md 的未读收件条目。"""
        bp = box_path(self.config.profile_dir)
        if not bp.is_file():
            return []
        try:
            raw = bp.read_text(encoding="utf-8")
        except OSError:
            return []
        safe_text = strip_box_vault_section(raw)
        items = unread_items(safe_text, "收件")
        out: list[dict[str, Any]] = []
        used = 0
        for idx, it in enumerate(items, start=1):
            text = " ".join(it.text.split()).strip()
            if not text:
                continue
            if out and used + len(text) + 16 > max_chars:
                break
            out.append({"index": idx, "date": it.date, "text": text})
            used += len(text) + 16
        return out

    def _compute_time_gap_for_persona(self) -> dict[str, Any]:
        """计算距最近一次真人互动（proactive.db human_turn）的分钟数，并与后台活动时间严格分离。"""
        human_dt: dt.datetime | None = None
        proactive_db = self.config.proactive_db_path
        if proactive_db.exists():
            try:
                with connect_db(proactive_db) as pconn:
                    row = pconn.execute(
                        """
                        SELECT occurred_at_us, occurred_at_utc
                        FROM events
                        WHERE event_kind = 'human_turn' AND countable = 1
                        ORDER BY occurred_at_us DESC
                        LIMIT 1
                        """
                    ).fetchone()
                    if row is not None:
                        if row["occurred_at_us"] is not None:
                            human_dt = dt.datetime.fromtimestamp(
                                int(row["occurred_at_us"]) / 1_000_000,
                                tz=dt.timezone.utc,
                            )
                        elif row["occurred_at_utc"]:
                            ts = dt.datetime.fromisoformat(str(row["occurred_at_utc"]))
                            if ts.tzinfo is None:
                                ts = ts.replace(tzinfo=dt.timezone.utc)
                            human_dt = ts.astimezone(dt.timezone.utc)
            except Exception:  # noqa: BLE001
                pass

        bg_dt: dt.datetime | None = None
        db_path = self.config.broker.db_path
        if db_path.exists():
            try:
                with connect_db(db_path) as conn:
                    row = conn.execute(
                        "SELECT updated_at FROM rev WHERE scope = ?",
                        (self.config.memory.profile,),
                    ).fetchone()
                    if row and row["updated_at"]:
                        ts = dt.datetime.fromisoformat(str(row["updated_at"]))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=dt.timezone.utc)
                        bg_dt = ts.astimezone(dt.timezone.utc)
            except Exception:  # noqa: BLE001
                pass
        state_file = self.config.profile_dir / "20_LongTerm" / "Entities" / "STATE.md"
        if state_file.is_file():
            try:
                st_dt = dt.datetime.fromtimestamp(state_file.stat().st_mtime, tz=dt.timezone.utc)
                if bg_dt is None or st_dt > bg_dt:
                    bg_dt = st_dt
            except OSError:
                pass

        human_iso = human_dt.isoformat(timespec="seconds") if human_dt is not None else None
        bg_iso = bg_dt.isoformat(timespec="seconds") if bg_dt is not None else None
        if human_dt is None:
            return {
                "minutes": None,
                "last_activity_at": None,
                "last_human_interaction_at": None,
                "last_background_activity_at": bg_iso,
            }
        mins = max(0, int((dt.datetime.now(dt.timezone.utc) - human_dt).total_seconds() // 60))
        return {
            "minutes": mins,
            "last_activity_at": human_iso,
            "last_human_interaction_at": human_iso,
            "last_background_activity_at": bg_iso,
        }

    def persona_context(
        self,
        payload: dict[str, Any],
        *,
        can_casual: bool = False,
    ) -> dict[str, Any]:
        """GET/POST /v1/persona/context：服务端统一出口，返回干净结构化人格上下文。"""
        raw_parts = payload.get("parts")
        if raw_parts is None or raw_parts == "":
            requested_parts = ["state", "recent_private", "box_inbox", "time_gap"]
        elif isinstance(raw_parts, str):
            requested_parts = [p.strip().lower() for p in raw_parts.split(",") if p.strip()]
        elif isinstance(raw_parts, list):
            requested_parts = [str(p).strip().lower() for p in raw_parts if str(p).strip()]
        else:
            raise ServiceError(400, "invalid_request", "parts must be comma-separated string or list")

        parts = [p for p in requested_parts if p in _PERSONA_ALLOWED_PARTS]
        try:
            max_chars = max(100, min(8000, int(payload.get("max_chars", 1200))))
            diary_days = max(1, min(14, int(payload.get("diary_days", 3))))
            state_max_chars = max(100, min(4000, int(payload.get("state_max_chars", 900))))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid persona context parameter: {exc}") from exc

        result: dict[str, Any] = {
            "ok": True,
            "profile": self.config.memory.profile,
            "parts": parts,
            "perspective_note": _build_perspective_note(self.config, for_impulse=False),
        }
        remaining = max_chars

        if "state" in parts:
            state_limit = min(state_max_chars, remaining)
            state_text = self._read_clean_state_for_persona(state_limit)
            result["state"] = state_text
            remaining = max(0, remaining - len(state_text))

        if "recent_private" in parts:
            priv_budget = max(200, remaining) if len(parts) == 1 else max(120, remaining)
            priv_items, gated = self._read_recent_private_for_persona(
                diary_days=diary_days,
                max_chars=priv_budget,
                can_casual=can_casual,
            )
            result["recent_private"] = priv_items
            if gated:
                result["recent_private_gated"] = True
            used_priv = sum(len(it.get("content", "")) for it in priv_items)
            remaining = max(0, remaining - used_priv)

        if "box_inbox" in parts:
            box_budget = max(200, remaining) if len(parts) == 1 else max(120, remaining)
            result["box_inbox"] = self._read_box_inbox_for_persona(box_budget)

        if "time_gap" in parts:
            result["time_gap"] = self._compute_time_gap_for_persona()

        return result

    def search(
        self,
        payload: dict[str, Any],
        *,
        client_id: str = "default",
        can_casual: bool = False,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        query = str(payload.get("query") or "").strip()
        if not query:
            raise ServiceError(400, "invalid_request", "query is required")
        k_val = payload.get("k")
        hops_val = payload.get("hops")
        k_override = int(k_val) if k_val is not None else None
        hops_override = int(hops_val) if hops_val is not None else None
        session_id = str(payload.get("session_id") or "").strip()
        inject_mode = bool(payload.get("inject", False))
        include_diary = str(payload.get("include_diary") or "never").strip().lower()
        if include_diary not in ("auto", "always", "never"):
            raise ServiceError(
                400,
                "invalid_request",
                f"include_diary must be auto/always/never, got: {include_diary!r}",
            )
        default_inc_media = "auto" if inject_mode else "never"
        include_media = str(payload.get("include_media") or default_inc_media).strip().lower()
        if include_media not in ("auto", "always", "never"):
            raise ServiceError(
                400,
                "invalid_request",
                f"include_media must be auto/always/never, got: {include_media!r}",
            )
        channel = str(payload.get("channel") or "").strip()
        mode = str(payload.get("mode") or "").strip()
        raw_types = payload.get("note_types") if payload.get("note_types") is not None else payload.get("types")
        note_types = _parse_str_list(raw_types) if raw_types is not None else None
        if not note_types:
            note_types = None
        raw_prefix = payload.get("path_prefix")
        path_prefix = str(raw_prefix).strip() if raw_prefix is not None and str(raw_prefix).strip() else None
        raw_inc_conn = payload.get("include_connected")
        include_connected = bool(raw_inc_conn) if raw_inc_conn is not None else None
        raw_inc_exc = payload.get("include_excerpt")
        include_excerpt = bool(raw_inc_exc) if raw_inc_exc is not None else None

        explicit_excl = _parse_str_list(payload.get("exclude_domains")) if payload.get("exclude_domains") is not None else []
        exclude_domains: set[str] | frozenset[str] = frozenset(explicit_excl)
        focused_work = False
        is_explicit_resume = bool(_EXPLICIT_RESUME_RE.search(query))

        if inject_mode and resolve_domain_filter is not None:
            try:
                dom_policy = resolve_domain_filter(
                    query,
                    channel=channel,
                    mode=mode,
                    client_can_casual=can_casual,
                    config=self.config,
                )
                focused_work = bool(dom_policy.get("focused_work", False))
                exclude_domains = exclude_domains | (dom_policy.get("exclude_domains") or frozenset())
            except Exception as exc:  # noqa: BLE001
                _logger.debug("resolve_domain_filter failed (ignored): %s", exc)

        if not session_id:
            result = self._call_search_notes(
                query,
                k_override=k_override,
                hops_override=hops_override,
                inject_mode=inject_mode,
                note_types=note_types,
                path_prefix=path_prefix,
                include_connected=include_connected,
                include_excerpt=include_excerpt,
                exclude_domains=exclude_domains,
            )
            raw_hits = list(result.get("hits") or [])
            if inject_mode:
                result = filter_hits_for_inject(result, self.config.memory.proactive.prefetch_min_score)
            diary_decision, diary_hits_count = self._maybe_attach_diary_hits(
                result,
                query=query,
                include_diary=include_diary,
                channel=channel,
                mode=mode,
                can_casual=can_casual,
            )
            self._maybe_attach_media_hits(
                result,
                query=query,
                include_media=include_media,
                can_casual=can_casual,
                focused_work=focused_work,
            )
            if inject_mode:
                self._maybe_attach_cognitive_overlay(
                    result,
                    query=query,
                    client_id=client_id,
                    session_id="",
                    focused_work=focused_work,
                    is_resume=is_explicit_resume,
                )
            revision = get_current_revision(self.config)
            result["revision"] = revision
            latency_ms = (time.perf_counter() - t0) * 1000.0
            self._write_recall_audit(
                client_id=client_id,
                session_id="",
                query=query,
                raw_hits=raw_hits,
                final_hits=list(result.get("hits") or []),
                revision=revision,
                latency_ms=latency_ms,
                chars=int(result.get("total_chars") or 0),
                diary_decision=diary_decision,
                diary_hits_count=diary_hits_count,
            )
            pending_notices = self._pending_notices(limit=3)
            if pending_notices:
                result["notices"] = pending_notices
            return result

        cd_key = (client_id, session_id)
        now_mono = time.monotonic()
        effective_search_query = query
        is_work_resume = False

        with self._cooldown_lock:
            self._prune_cooldowns_locked()
            session_cd = self._cooldowns.setdefault(cd_key, {})
            expired = [p for p, rem in session_cd.items() if rem - 1 <= 0]
            for p in expired:
                del session_cd[p]
            for p in list(session_cd):
                session_cd[p] -= 1
            blocked = set(session_cd.keys())

            saved_focus = self._work_focus_stack.get(cd_key)
            if (
                saved_focus is not None
                and now_mono - float(saved_focus.get("ts") or 0.0) <= _WORK_FOCUS_TTL_SECONDS
                and not focused_work
                and (
                    is_explicit_resume
                    or (len(query) <= 24 and bool(_SHORT_WORK_ANAPHORA_RE.search(query)))
                )
                and (
                    not bool(saved_focus.get("last_turn_was_work", False))
                    or len(query) <= 20
                )
            ):
                saved_kw = str(saved_focus.get("keywords") or "").strip()
                if saved_kw:
                    effective_search_query = f"{query} {saved_kw}".strip()
                    is_work_resume = True
                    focused_work = True
                    if inject_mode:
                        exclude_domains = exclude_domains | frozenset({"daily"})
                    for resume_slot in saved_focus.get("cooldown_slots") or ():
                        blocked.discard(str(resume_slot))
                    for resume_path in saved_focus.get("paths") or ():
                        blocked.discard(str(resume_path))

        result = self._call_search_notes(
            effective_search_query,
            k_override=k_override,
            hops_override=hops_override,
            cooldown_blocked=blocked,
            inject_mode=inject_mode,
            note_types=note_types,
            path_prefix=path_prefix,
            include_connected=include_connected,
            include_excerpt=include_excerpt,
            exclude_domains=exclude_domains,
        )
        raw_hits = list(result.get("hits") or [])
        if inject_mode:
            result = filter_hits_for_inject(result, self.config.memory.proactive.prefetch_min_score)

        final_hits = list(result.get("hits") or [])
        with self._cooldown_lock:
            session_cd = self._cooldowns.setdefault(cd_key, {})
            new_slots: list[str] = []
            new_paths: list[str] = []
            for hit in final_hits:
                hit_path = str(hit.get("path") or "").strip()
                if hit_path:
                    sec_key = str(hit.get("section_key") or "").strip()
                    cd_slot = f"{hit_path}#{sec_key}" if sec_key else hit_path
                    session_cd[cd_slot] = self._default_cooldown_turns
                    new_slots.append(cd_slot)
                    new_paths.append(hit_path)

            if focused_work:
                if is_work_resume and cd_key in self._work_focus_stack:
                    entry = self._work_focus_stack[cd_key]
                    entry["ts"] = now_mono
                    entry["last_turn_was_work"] = True
                    if new_slots:
                        entry["cooldown_slots"] = tuple(dict.fromkeys([*entry.get("cooldown_slots", ()), *new_slots]))
                    if new_paths:
                        entry["paths"] = tuple(dict.fromkeys([*entry.get("paths", ()), *new_paths]))
                else:
                    cleaned_kw = " ".join(_ANAPHORA_STRIP_RE.sub(" ", query).split()).strip()
                    if len(cleaned_kw) >= 2:
                        self._work_focus_stack[cd_key] = {
                            "keywords": cleaned_kw[:160],
                            "cooldown_slots": tuple(new_slots),
                            "paths": tuple(new_paths),
                            "ts": now_mono,
                            "last_turn_was_work": True,
                        }
            elif cd_key in self._work_focus_stack:
                self._work_focus_stack[cd_key]["last_turn_was_work"] = False
            self._prune_cooldowns_locked()

        eff_inc_diary = "never" if is_work_resume and include_diary == "auto" else include_diary
        diary_decision, diary_hits_count = self._maybe_attach_diary_hits(
            result,
            query=query,
            include_diary=eff_inc_diary,
            channel=channel,
            mode=mode,
            can_casual=can_casual,
        )
        if is_work_resume and include_diary == "auto":
            result["diary_gate_reason"] = "focused_work"
            diary_decision = "deny:focused_work"
        self._maybe_attach_media_hits(
            result,
            query=effective_search_query,
            include_media=include_media,
            can_casual=can_casual,
            focused_work=focused_work,
        )
        if inject_mode:
            self._maybe_attach_cognitive_overlay(
                result,
                query=query,
                client_id=client_id,
                session_id=session_id,
                focused_work=focused_work,
                is_resume=bool(is_explicit_resume or is_work_resume),
            )
        revision = get_current_revision(self.config)
        result["revision"] = revision
        latency_ms = (time.perf_counter() - t0) * 1000.0
        self._write_recall_audit(
            client_id=client_id,
            session_id=session_id,
            query=query,
            raw_hits=raw_hits,
            final_hits=list(result.get("hits") or []),
            revision=revision,
            latency_ms=latency_ms,
            chars=int(result.get("total_chars") or 0),
            diary_decision=diary_decision,
            diary_hits_count=diary_hits_count,
        )
        if self.config.memory.proactive.enabled:
            receipts = self._proactive_store().list_pending_receipts(
                client_id=client_id,
                session_id=session_id,
            )
            if receipts:
                result["review_receipts"] = receipts
        pending_notices = self._pending_notices(limit=3)
        if pending_notices:
            result["notices"] = pending_notices
        return result

    def read_note(
        self,
        payload: dict[str, Any],
        *,
        can_casual: bool = False,
    ) -> dict[str, Any]:
        note_ref = str(payload.get("note") or "").strip()
        if not note_ref:
            raise ServiceError(400, "invalid_request", "note is required")
        block = payload.get("block")
        block_name = str(block).strip() if block is not None and str(block).strip() else None

        profile_root = self.config.profile_dir.resolve()
        candidate = (profile_root / note_ref).resolve()

        # 防止路径穿越出 profile_dir
        if profile_root not in candidate.parents and candidate != profile_root:
            raise ServiceError(403, "forbidden", "path outside profile directory")

        if not candidate.exists() or not candidate.is_file():
            # 回退按标题或文件名在索引库中查找
            resolved_rel = self._lookup_note_relpath(note_ref)
            if resolved_rel is None:
                raise ServiceError(404, "not_found", f"note not found: {note_ref}")
            candidate = (profile_root / resolved_rel).resolve()
            if not candidate.exists():
                raise ServiceError(404, "not_found", f"note file missing: {resolved_rel}")

        rel_path = candidate.relative_to(profile_root).as_posix()
        if rel_path.lower().startswith("30_diary/private/") and self.config.memory.diary_gate and not can_casual:
            raise ServiceError(403, "forbidden", "private diary gate is enabled")

        is_box = _is_box_note_path(rel_path)
        if is_box and block_name and "保险柜" in block_name:
            raise ServiceError(403, "forbidden", "BOX vault section is not readable")

        raw = candidate.read_text(encoding="utf-8")
        if is_box:
            raw = strip_box_vault_section(raw)
        parsed = parse_note(candidate, raw)
        content = raw
        if block_name:
            extracted = _extract_section(parsed.body, rf"^#{{1,6}}\s+.*{re.escape(block_name)}")
            content = extracted if extracted else ""

        return {
            "path": rel_path,
            "title": parsed.title,
            "block": block_name,
            "content": content,
        }

    def _lookup_note_relpath(self, note_ref: str) -> str | None:
        db_path = self.config.broker.db_path
        if not db_path.exists():
            return None
        stem = note_ref[:-3] if note_ref.lower().endswith(".md") else note_ref
        with connect_db(db_path) as conn:
            row = conn.execute(
                "SELECT path FROM notes WHERE path = ? OR title = ? LIMIT 1",
                (note_ref.replace("\\", "/"), stem),
            ).fetchone()
            return str(row["path"]) if row else None

    def _validate_note_api_path(self, rel_path: str) -> tuple[Path, str]:
        """校验 /v1/note 路径：必须落在 profile_dir 内的 20_LongTerm/ 或 10_Working/ 下，禁止穿越与受限目录。"""
        raw = str(rel_path or "").replace("\\", "/").strip()
        while raw.startswith("./"):
            raw = raw[2:]
        if not raw or raw.startswith("/") or ":" in raw:
            raise ServiceError(403, "forbidden", f"path outside allowed directories: {rel_path}")
        parts = Path(raw).parts
        if any(p in ("..", ".", "") for p in parts):
            raise ServiceError(403, "forbidden", f"invalid path segment: {rel_path}")
        if any(p.startswith(".") for p in parts):
            raise ServiceError(403, "forbidden", f"hidden path is not allowed: {rel_path}")

        profile_root = self.config.profile_dir.resolve()
        cur = self.config.profile_dir
        for part in parts:
            cur = cur / part
            if cur.exists() and cur.is_symlink():
                raise ServiceError(403, "forbidden", f"symlink access denied: {rel_path}")

        candidate = (self.config.profile_dir / Path(*parts)).resolve()
        if not candidate.is_relative_to(profile_root):
            raise ServiceError(403, "forbidden", "path outside profile directory")

        canonical_rel = candidate.relative_to(profile_root).as_posix()
        lower_rel = canonical_rel.lower()
        if not any(lower_rel.startswith(prefix) for prefix in _NOTE_API_ALLOWED_PREFIXES):
            raise ServiceError(403, "forbidden", f"path not in 20_LongTerm/ or 10_Working/: {canonical_rel}")
        return candidate, canonical_rel

    def _resolve_note_by_title(self, title_ref: str) -> str | None:
        """在 20_LongTerm/ 与 10_Working/ 中按标题或 stem 查找笔记相对路径。"""
        stem = title_ref[:-3] if title_ref.lower().endswith(".md") else title_ref
        db_path = self.config.broker.db_path
        if db_path.exists():
            with connect_db(db_path) as conn:
                row = conn.execute(
                    "SELECT path FROM notes WHERE title = ? OR path = ? LIMIT 1",
                    (stem, title_ref.replace("\\", "/")),
                ).fetchone()
                if row:
                    return str(row["path"])
                all_rows = conn.execute("SELECT path, title, fm_json FROM notes").fetchall()
                for r in all_rows:
                    rel = str(r["path"])
                    if Path(rel).stem == stem:
                        return rel
                    try:
                        fm = json.loads(r["fm_json"] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        fm = {}
                    if isinstance(fm, dict):
                        if str(fm.get("title") or "").strip() == stem:
                            return rel
                        aliases = fm.get("aliases") or []
                        if isinstance(aliases, list) and any(str(a).strip() == stem for a in aliases):
                            return rel
            return None

        # 仅在索引库尚未建立时，才回退扫描允许目录（轻量只读 frontmatter，不执行完整 parse_note）
        for subdir in ("20_LongTerm", "10_Working"):
            base = self.config.profile_dir / subdir
            if not base.exists() or base.is_symlink():
                continue
            for md in sorted(base.rglob("*.md")):
                if md.is_symlink():
                    continue
                rel_parts = md.relative_to(self.config.profile_dir).parts
                if any(p.startswith(".") for p in rel_parts):
                    continue
                if md.stem == stem or md.name == title_ref:
                    return "/".join(rel_parts)
                try:
                    raw = md.read_text(encoding="utf-8", errors="replace")
                    fm, _ = split_frontmatter(raw)
                except Exception:  # noqa: BLE001
                    continue
                if str(fm.get("title") or "").strip() == stem:
                    return "/".join(rel_parts)
                aliases = fm.get("aliases") or []
                if isinstance(aliases, str):
                    aliases = [aliases]
                if isinstance(aliases, list) and any(str(a).strip() == stem for a in aliases):
                    return "/".join(rel_parts)
        return None

    def get_note(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/note：按 title 或 path 读取 20_LongTerm/ 与 10_Working/ 下的单篇笔记。"""
        raw_path = str(payload.get("path") or "").strip()
        raw_title = str(payload.get("title") or "").strip()
        if not raw_path and not raw_title:
            raise ServiceError(400, "invalid_request", "title or path is required")

        if raw_path:
            candidate, rel_path = self._validate_note_api_path(raw_path)
            if not candidate.exists() or not candidate.is_file():
                raise ServiceError(404, "not_found", f"note not found: {rel_path}")
        else:
            found_rel = self._resolve_note_by_title(raw_title)
            if found_rel is None:
                raise ServiceError(404, "not_found", f"note not found: {raw_title}")
            candidate, rel_path = self._validate_note_api_path(found_rel)
            if not candidate.exists() or not candidate.is_file():
                raise ServiceError(404, "not_found", f"note file missing: {rel_path}")

        raw = candidate.read_text(encoding="utf-8")
        if _is_box_note_path(rel_path):
            raw = strip_box_vault_section(raw)
        parsed = parse_note(candidate, raw)
        fm = parsed.frontmatter
        summary = " ".join(str(fm.get("summary") or "").split()).strip()
        if not summary:
            summary = _derive_fallback_summary(parsed.body, max_chars=100)
        updated = str(fm.get("updated") or "").strip()

        seen_links: set[tuple[str, str]] = set()
        links: list[dict[str, str]] = []
        for lnk in parsed.links:
            key = (lnk.dst_title, lnk.relation)
            if key not in seen_links:
                seen_links.add(key)
                links.append({"title": lnk.dst_title, "relation": lnk.relation})

        truncated = len(raw) > _NOTE_API_MAX_CONTENT_CHARS
        content = raw[:_NOTE_API_MAX_CONTENT_CHARS] if truncated else raw

        result: dict[str, Any] = {
            "title": str(fm.get("title") or parsed.title),
            "path": rel_path,
            "summary": summary,
            "content": content,
            "links": links,
            "updated": updated,
        }
        if truncated:
            result["truncated"] = True
        return result

    def write_note(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        content = str(payload.get("content") or "").strip()
        if not content:
            raise ServiceError(400, "invalid_request", "content is required")

        note_type = str(payload.get("type") or "fact").strip().lower()
        links_raw = payload.get("links") or []
        if isinstance(links_raw, str):
            links = [x.strip() for x in links_raw.split(",") if x.strip()]
        elif isinstance(links_raw, list):
            links = [str(x).strip() for x in links_raw if str(x).strip()]
        else:
            links = []

        tags_raw = payload.get("tags") or []
        if isinstance(tags_raw, str):
            tags = [x.strip() for x in tags_raw.split(",") if x.strip()]
        elif isinstance(tags_raw, list):
            tags = [str(x).strip() for x in tags_raw if str(x).strip()]
        else:
            tags = []

        supersedes = payload.get("supersedes")
        fact_key = payload.get("fact_key")
        title_raw = str(payload.get("title") or "").strip()
        aliases = _parse_str_list(payload.get("aliases"))
        keys = (
            _parse_str_list(payload.get("keys"))
            if "keys" in payload and payload.get("keys") is not None
            else _extract_hard_anchor_keys(
                title_raw or (content.splitlines()[0].lstrip("#").strip()[:60]),
                str(fact_key) if fact_key else None,
                aliases,
            )
        )
        keys2 = _parse_str_list(payload.get("keys2"))
        order = normalize_trigger_order(payload.get("order"), default=100)

        if not title_raw:
            first_line = content.splitlines()[0].lstrip("#").strip()
            title_raw = first_line[:60] if first_line else f"{note_type}-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"

        target_subdir = _TYPE_DIR_MAP.get(note_type)
        if target_subdir is None:
            allowed = ", ".join(sorted(_TYPE_DIR_MAP))
            raise ServiceError(400, "invalid_request", f"unsupported note type: {note_type!r} (allowed: {allowed})")

        today_str = dt.date.today().isoformat()
        target_dir = self.config.profile_dir / target_subdir

        safe_stem = _sanitize_filename(title_raw)
        upsert = bool(payload.get("upsert"))
        force = bool(payload.get("force", False))
        previous_content = str(payload.get("previous_content") or "").strip()
        is_entities_dir = target_subdir.lower() == "20_longterm/entities"

        if "proactive_owned" in payload and payload.get("proactive_owned") is not None:
            proactive_owned = bool(payload.get("proactive_owned"))
        else:
            proactive_owned = True

        summary_raw = " ".join(str(payload.get("summary") or "").split()).strip()
        if summary_raw:
            summary_val = summary_raw[:120] if len(summary_raw) <= 120 else (summary_raw[:119].rstrip() + "…")
        else:
            summary_val = _derive_fallback_summary(content, max_chars=100)

        with self._write_lock, self._cross_process_write_lock():
            created_str = today_str
            existing_target: Path | None = None
            if upsert:
                existing_target = _find_upsert_target(target_dir, safe_stem, previous_content, tags)
            if upsert and "hermes-mirror" in tags and existing_target is None:
                return {
                    "ok": True,
                    "path": None,
                    "title": title_raw,
                    "revision": get_current_revision(self.config),
                    "orphan_warning": False,
                    "suggested_links": [],
                    "skipped": "mirror_no_target",
                }

            if existing_target is not None:
                # 镜像/更新语义：原地覆盖，保留原文件路径与 created，不再另存带时间戳的副本
                target_file = existing_target
                try:
                    prev_meta = parse_note(
                        existing_target,
                        existing_target.read_text(encoding="utf-8", errors="replace"),
                    ).frontmatter or {}
                except Exception:  # noqa: BLE001
                    prev_meta = {}

                raw_po = prev_meta.get("proactive_owned")
                is_proactive_owned = raw_po is True or str(raw_po or "").strip().lower() == "true"
                is_mirror = "hermes-mirror" in tags
                if not is_proactive_owned and not is_mirror and not force:
                    raise ServiceError(
                        409,
                        "conflict",
                        f"refusing to overwrite manual note without proactive_owned: {existing_target.name}",
                    )

                created_str = str(prev_meta.get("created") or "").strip() or today_str
                prev_title = str(prev_meta.get("title") or "").strip()
                if prev_title:
                    title_raw = prev_title
            else:
                pf = _resolve_persona_fields(self.config)
                entities_wl_lower = {w.lower() for w in pf["entity_whitelist"]}
                if is_entities_dir and f"{safe_stem}.md".lower() not in entities_wl_lower:
                    wl_label = " / ".join(pf["entity_whitelist"])
                    raise ServiceError(
                        400,
                        "invalid_request",
                        f"20_LongTerm/Entities/ 仅允许白名单文件 ({wl_label})，禁止新建: {safe_stem}.md",
                    )
                target_file = target_dir / f"{safe_stem}.md"
                if target_file.exists():
                    if is_entities_dir:
                        raise ServiceError(
                            400,
                            "invalid_request",
                            f"20_LongTerm/Entities/ 禁止新建非白名单副本: {target_file.name}",
                        )
                    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                    target_file = target_dir / f"{safe_stem}-{stamp}.md"

            target_dir.mkdir(parents=True, exist_ok=True)
            fm_lines = [
                "---",
                f"type: {note_type}",
                f"title: {json.dumps(title_raw, ensure_ascii=False)}",
                f"proactive_owned: {'true' if proactive_owned else 'false'}",
                f"summary: {json.dumps(summary_val, ensure_ascii=False)}",
                f"created: {created_str}",
                f"updated: {today_str}",
                f"source: {identity.display_source}",
                f"domain: {identity.domain}",
                f"tags: {json.dumps(tags, ensure_ascii=False)}",
                "status: active",
                f"supersedes: {json.dumps(supersedes, ensure_ascii=False) if supersedes else 'null'}",
                f"fact_key: {json.dumps(fact_key, ensure_ascii=False) if fact_key else 'null'}",
                f"keys: {json.dumps(keys, ensure_ascii=False)}",
                f"keys2: {json.dumps(keys2, ensure_ascii=False)}",
                f"order: {order}",
            ]
            if "hermes-mirror" in tags:
                # 记录本次正文的指纹：下一次编辑记忆时据此精确命中同一条，不必靠标题猜
                fm_lines.append(f"mirror_hash: {hashlib.sha256(_norm_text(content).encode('utf-8')).hexdigest()}")
            if aliases:
                fm_lines.append(f"aliases: {json.dumps(aliases, ensure_ascii=False)}")
            fm_lines.append("---")
            body_lines = [f"# {title_raw}", "", content]
            if links:
                body_lines.append("")
                body_lines.append("## 关联")
                for link in links:
                    clean_link = link.strip("[]")
                    body_lines.append(f"- related_to [[{clean_link}]]")

            full_text = "\n".join(fm_lines + body_lines) + "\n"
            atomic_write_text(target_file, full_text)
            stats = reindex(self.config)

        self._sync_agy_quiet()

        rel_path = target_file.relative_to(self.config.profile_dir).as_posix()
        parsed = parse_note(target_file, full_text)
        has_links = bool(parsed.links)

        suggested_links: list[str] = []
        if not has_links:
            search_res = search_notes(self.config, title_raw + " " + content[:80], k_override=4)
            for hit in search_res.get("hits", []):
                hit_title = str(hit.get("title") or "")
                if hit_title and hit_title != title_raw and hit_title not in suggested_links:
                    suggested_links.append(hit_title)
                if len(suggested_links) >= 3:
                    break

        return {
            "ok": True,
            "path": rel_path,
            "title": title_raw,
            "revision": stats.revision,
            "orphan_warning": not has_links,
            "suggested_links": suggested_links,
        }

    def write_fact_section(
        self,
        *,
        rel_path: str,
        section_title: str,
        section_key: str,
        content: str,
    ) -> dict[str, Any]:
        """在线程锁 + 跨进程文件锁内把 fact 小节并入已有大类页，并重索引、刷新小节活跃度与 agy 规则。"""
        clean_content = str(content or "").strip()
        if not clean_content:
            raise ServiceError(400, "invalid_request", "content is required")
        clean_rel = str(rel_path or "").replace("\\", "/").strip()
        if not clean_rel:
            raise ServiceError(400, "invalid_request", "rel_path is required")
        norm_key = normalize_section_key(section_key) or str(section_key or "").strip()
        if not norm_key:
            raise ServiceError(400, "invalid_request", "section_key is required")

        with self._write_lock, self._cross_process_write_lock():
            try:
                changed = upsert_page_section(
                    self.config.profile_dir / clean_rel,
                    section_title,
                    norm_key,
                    clean_content,
                )
            except ValueError as exc:
                raise ServiceError(400, "invalid_request", str(exc)) from exc
            if changed:
                stats = reindex(self.config)
                revision = stats.revision
            else:
                revision = get_current_revision(self.config)
            touch_sections_access(self.config, [(clean_rel, norm_key)], as_update=True)

        self._sync_agy_quiet()
        return {
            "ok": True,
            "path": clean_rel,
            "title": section_title,
            "merged": True,
            "section_key": norm_key,
            "revision": revision,
        }

    def write_note_mcp(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """MCP memory_write 统一入口：fact 默认并入三本大类页。

        与夜间复盘同口径：``fact_key`` 只用于命中已有页，不再让写入跳过归并另开新页；
        自造的 ``FACT-NN-`` 编号（目标页不存在）也不再新建独立页，剥掉前缀后按常规大类页路由。
        只有显式 ``create_page=true`` 才允许新建独立 fact 页。
        """
        content = str(payload.get("content") or "")
        note_type = str(payload.get("type") or "fact").strip().lower()
        title = payload.get("title")
        fact_key_raw = payload.get("fact_key")
        fact_key = str(fact_key_raw).strip() if fact_key_raw is not None and str(fact_key_raw).strip() else None
        section_key = payload.get("section_key")
        merge_into = payload.get("merge_into")
        create_page = bool(payload.get("create_page"))

        effective_title = str(title).strip() if title is not None and str(title).strip() else None
        if not effective_title:
            first_line = (
                content.splitlines()[0].lstrip("#").strip()
                if content.strip()
                else ""
            )
            effective_title = first_line[:60] or None

        if note_type == "fact" and effective_title and not create_page:
            clean_title = re.sub(r"^FACT-\d{2}-", "", effective_title).strip() or effective_title
            rel: str | None = None
            page_name_title = False

            if fact_key:
                fk_rel = _find_existing_fact_key_path(self.config, fact_key)
                if fk_rel and fk_rel.startswith("20_LongTerm/Facts/"):
                    fk_path = self.config.profile_dir / fk_rel
                    try:
                        fk_text = fk_path.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        fk_text = ""
                    if "<!-- agentbrain:managed:start -->" in fk_text:
                        rel = fk_rel

            if rel is None and re.match(r"^FACT-\d{2}-", effective_title):
                # 显式 FACT-NN 标题只在目标页已存在时并入（如 FACT-01-工作）；
                # 目标页不存在（自造编号）不再新开页，剥掉前缀走常规大类页路由。
                safe_stem = _sanitize_filename(effective_title)
                existing_fact = self.config.profile_dir / "20_LongTerm" / "Facts" / f"{safe_stem}.md"
                if existing_fact.is_file():
                    rel = existing_fact.relative_to(self.config.profile_dir).as_posix()
                    page_name_title = True

            if rel is None:
                root_rel = _find_section_root_target(self.config, "fact", section_key)
                merge_rel = (
                    _find_merge_target_path(self.config, str(merge_into), sub_dir="20_LongTerm/Facts")
                    if merge_into
                    else None
                )
                if root_rel is not None and merge_rel is not None and root_rel != merge_rel:
                    # section_key 首段是硬归属（工具→工作），与 merge_into 冲突时以它为准，避免工具事实落进创意页。
                    rel = root_rel
                else:
                    rel = merge_rel or root_rel
                if rel is None:
                    rel = _find_merge_target_path(self.config, clean_title, sub_dir="20_LongTerm/Facts")
                if rel is None:
                    rel = _find_merge_target_path(self.config, "工作", sub_dir="20_LongTerm/Facts")

            if rel is not None:
                page_title = Path(rel).stem.split("-", 2)[-1]
                clean_sec_key = str(section_key or "").strip()
                if page_name_title:
                    first_line = (
                        content.splitlines()[0].lstrip("#").strip()[:60]
                        if content.strip()
                        else ""
                    )
                    sec_title = (
                        clean_sec_key.split(".")[-1].strip()
                        if clean_sec_key
                        else (first_line or page_title)
                    )
                else:
                    sec_title = clean_title
                key = clean_sec_key or f"{page_title}.{sec_title}"
                return self.write_fact_section(
                    rel_path=rel,
                    section_title=sec_title,
                    section_key=key,
                    content=content,
                )

        normalized_title = (
            normalize_note_title(self.config.profile_dir, note_type, effective_title)
            if effective_title
            else title
        )
        return self.write_note(
            {
                "content": content,
                "type": note_type,
                "links": payload.get("links") or [],
                "tags": payload.get("tags") or [],
                "supersedes": payload.get("supersedes"),
                "fact_key": fact_key,
                "title": normalized_title,
            },
            identity=identity,
        )

    def handoff(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        action = str(payload.get("action") or "read").strip().lower()
        if action == "read":
            return read_handoff(self.config)
        if action == "upsert":
            try:
                with self._write_lock, self._cross_process_write_lock():
                    result = upsert_handoff(
                        self.config,
                        task_key=str(payload.get("task_key") or ""),
                        status=str(payload.get("status") or "open"),
                        summary=str(payload.get("summary") or ""),
                        next_steps=payload.get("next_steps"),
                        touched_files=payload.get("touched_files"),
                        updated_by=identity.display_source,
                    )
                self._sync_agy_quiet()
                return result
            except ValueError as exc:
                raise ServiceError(400, "invalid_request", str(exc)) from exc
        raise ServiceError(400, "invalid_request", f"unsupported handoff action: {action}")

    def diary(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        action = str(payload.get("action") or "read").strip().lower()
        ledger = str(payload.get("ledger") or "public").strip().lower()
        try:
            if action == "append":
                with self._write_lock, self._cross_process_write_lock():
                    result = append_diary(
                        self.config,
                        ledger=ledger,
                        content=str(payload.get("content") or ""),
                        author=identity.display_source,
                        kind=str(payload.get("kind") or "daily"),
                        occurred_hint=str(payload.get("occurred_hint") or "").strip(),
                        can_casual=identity.can_casual,
                    )
                # 日记正文不进检索、不进 boot，但「今日日记」那一行状态会写进
                # agy 的规则文件，所以写完要刷一次，否则另一端看到的条数是过期的。
                self._sync_agy_quiet()
                return result
            if action == "read":
                recent_days = int(payload.get("recent_days", 3))
                return read_diary(
                    self.config,
                    ledger=ledger,
                    recent_days=recent_days,
                    can_casual=identity.can_casual,
                )
        except DiaryGateError as exc:
            raise ServiceError(403, "forbidden", str(exc)) from exc
        except (ValueError, TypeError) as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc
        raise ServiceError(400, "invalid_request", f"unsupported diary action: {action}")

    def status(self) -> dict[str, Any]:
        db_path = self.config.broker.db_path
        notes_cnt = chunks_cnt = links_cnt = revision = 0
        updated_at: str | None = None
        index_age_seconds: int | None = None

        if db_path.exists():
            with connect_db(db_path) as conn:
                notes_cnt = int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])
                chunks_cnt = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
                links_cnt = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
                rev_row = conn.execute(
                    "SELECT revision, updated_at FROM rev WHERE scope = ?",
                    (self.config.memory.profile,),
                ).fetchone()
                if rev_row:
                    revision = int(rev_row["revision"])
                    updated_at = str(rev_row["updated_at"])
                    try:
                        ts = dt.datetime.fromisoformat(updated_at)
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=dt.timezone.utc)
                        index_age_seconds = max(
                            0,
                            int((dt.datetime.now(dt.timezone.utc) - ts).total_seconds()),
                        )
                    except ValueError:
                        pass

        return {
            "ok": True,
            "profile": self.config.memory.profile,
            "notes": notes_cnt,
            "chunks": chunks_cnt,
            "links": links_cnt,
            "revision": revision,
            "updated_at": updated_at,
            "index_age_seconds": index_age_seconds,
            "pid": os.getpid(),
            "started_at": _PROCESS_STARTED_AT,
            "code_fingerprint": _CODE_FINGERPRINT,
            "config_mtime": self._config_mtime(),
            "soul_drift": self._check_soul_drift(),
            "media": get_media_stats(self.config),
        }

    def _proactive_store(self):
        from agentbrain.proactive import ProactiveStore

        return ProactiveStore.from_app_config(self.config)

    def _impulse_store(self) -> ImpulseStore:
        return ImpulseStore.from_app_config(self.config)

    def rhythm(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET /v1/rhythm：返回自适应作息画像、聚类簇与今日动态时段表。"""
        from agentbrain.rhythm import compute_rhythm_profile

        raw_days = (payload or {}).get("lookback_days", 21)
        try:
            lookback_days = max(3, min(60, int(raw_days)))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid lookback_days: {exc}") from exc
        return compute_rhythm_profile(self.config, lookback_days=lookback_days)

    def impulse_explore(self, payload: dict[str, Any], *, can_casual: bool = False) -> dict[str, Any]:
        """POST /v1/impulse/explore：手动或按需触发一次全球多语种自主网页漫游。"""
        from agentbrain.explorer import run_web_exploration

        if self.config.memory.diary_gate and not can_casual:
            return {"ok": True, "added": 0, "skipped_reason": "non_casual_client"}
        force = bool(payload.get("force", True))
        raw_news = payload.get("want_news")
        want_news = bool(raw_news) if raw_news is not None else None
        return run_web_exploration(
            self.config,
            store=self._impulse_store(),
            force=force,
            want_news=want_news,
        )

    def impulse_world(self, payload: dict[str, Any], *, can_casual: bool = False) -> dict[str, Any]:
        """GET /v1/impulse/world：返回近期自主上网看过的内容与我的想法清单。"""
        if self.config.memory.diary_gate and not can_casual:
            return {"ok": True, "items": []}
        try:
            limit = max(1, min(30, int(payload.get("limit", 10))))
            days = max(1, min(30, int(payload.get("days", 7))))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid world parameter: {exc}") from exc
        items = self._impulse_store().list_world_watch(limit=limit, days=days)
        return {"ok": True, "count": len(items), "items": items}

    def impulse_pool(self, payload: dict[str, Any], *, can_casual: bool = False) -> dict[str, Any]:
        """GET /v1/impulse/pool：返回念头池、持续线索与反馈权重快照。"""
        allow_casual = bool(can_casual or not self.config.memory.diary_gate)
        try:
            limit = max(1, min(50, int(payload.get("limit", 12))))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid limit: {exc}") from exc
        return self._impulse_store().snapshot(allow_casual=allow_casual, limit=limit)

    def impulse_curate(self, payload: dict[str, Any], *, can_casual: bool = False) -> dict[str, Any]:
        """POST /v1/impulse/curate：执行一次后台静默策展（跨端/长周期/线索/收件/近期私账）。"""
        allow_casual = bool(can_casual or not self.config.memory.diary_gate)
        store = self._impulse_store()
        res = curate_impulses(self.config, store, can_casual=allow_casual)
        snap = store.snapshot(allow_casual=allow_casual, limit=10)
        return {**res, "pending_count": snap["pending_count"]}

    def impulse_next(self, payload: dict[str, Any], *, can_casual: bool = False) -> dict[str, Any]:
        """POST /v1/impulse/next：按动机打分挑选下一张念头卡片，并可选联动 focus_guard。"""
        allow_casual = bool(can_casual or not self.config.memory.diary_gate)
        channel = str(payload.get("channel") or "").strip()
        user_state = str(payload.get("user_state") or "idle").strip().lower()
        claim = bool(payload.get("claim", True))
        auto_curate = bool(payload.get("auto_curate", True))
        try:
            min_score = float(payload.get("min_score", 0.20))
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid min_score: {exc}") from exc

        # 可选：如果客户端传入用户最近一句真人发言，顺带跑一次 focus_guard 供调度侧参考
        focus_info: dict[str, Any] | None = None
        recent_user_text = str(payload.get("recent_user_text") or "").strip()
        if recent_user_text and should_recall_diary is not None:
            ok_casual, focus_reason = should_recall_diary(
                recent_user_text,
                channel=str(payload.get("recent_user_channel") or ""),
                client_can_casual=allow_casual,
                config=self.config,
            )
            focus_info = {"allow_casual": ok_casual, "reason": focus_reason}
            if user_state == "idle" and focus_reason == "focused_work":
                user_state = "post_work"

        from agentbrain.rhythm import compute_rhythm_profile

        rhythm_profile = compute_rhythm_profile(self.config)
        store = self._impulse_store()
        card = store.pick_next(
            channel=channel,
            user_state=user_state,
            allow_casual=allow_casual,
            claim=claim,
            min_score=min_score,
            rhythm_profile=rhythm_profile,
        )
        curated_info: dict[str, Any] | None = None
        if card is None and auto_curate:
            # 同步补救策展时不做 LLM 发酵，保证 /v1/impulse/next 低延迟返回
            curated_info = curate_impulses(self.config, store, can_casual=allow_casual, ferment=False)
            card = store.pick_next(
                channel=channel,
                user_state=user_state,
                allow_casual=allow_casual,
                claim=claim,
                min_score=min_score,
                rhythm_profile=rhythm_profile,
            )

        out: dict[str, Any] = {
            "ok": True,
            "impulse": card,
            "user_state": user_state,
            "rhythm_slot": rhythm_profile.get("current_slot"),
            "perspective_note": _build_perspective_note(self.config, for_impulse=True),
        }
        if focus_info is not None:
            out["focus_guard"] = focus_info
        if curated_info is not None:
            out["auto_curated"] = curated_info
        return out

    def impulse_sent(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/impulse/sent：记录前台实际发出的单条主动消息正文（供反重复镜子即时生效）。"""
        raw_id = payload.get("impulse_id")
        sent_text = str(payload.get("sent_text") or "").strip()
        if raw_id is None or not sent_text:
            raise ServiceError(400, "invalid_request", "impulse_id and sent_text are required")
        try:
            impulse_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid impulse_id: {exc}") from exc
        return self._impulse_store().record_sent(impulse_id=impulse_id, sent_text=sent_text)

    def impulse_feedback(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/impulse/feedback：写回互动反馈（replied_deep/replied_brief/ignored/silent）。"""
        raw_id = payload.get("impulse_id")
        outcome = str(payload.get("outcome") or "").strip().lower()
        note = str(payload.get("note") or "").strip()
        sent_text = str(payload.get("sent_text") or "").strip()
        raw_seed = payload.get("thread_seed")
        thread_seed = raw_seed if isinstance(raw_seed, dict) else None
        if raw_id is None or not outcome:
            raise ServiceError(400, "invalid_request", "impulse_id and outcome are required")
        try:
            impulse_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ServiceError(400, "invalid_request", f"invalid impulse_id: {exc}") from exc
        try:
            return self._impulse_store().record_feedback(
                impulse_id=impulse_id,
                outcome=outcome,
                note=note,
                sent_text=sent_text,
                thread_seed=thread_seed,
            )
        except ValueError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc

    def impulse_thread(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/impulse/thread：手动新增、更新或完结一条持续个人线索。"""
        title = str(payload.get("title") or "").strip()
        summary = str(payload.get("summary") or title).strip()
        slug = str(payload.get("slug") or "").strip() or None
        stage = str(payload.get("stage") or "active").strip().lower()
        if not title:
            raise ServiceError(400, "invalid_request", "title is required")
        try:
            row = self._impulse_store().upsert_thread(
                title=title,
                summary=summary,
                slug=slug,
                stage=stage,
                source="manual",
            )
            return {"ok": True, "thread": row}
        except ValueError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc

    def review_events(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """写入一条或多条主动评审事件（凭证脱敏 + 超限显式 413 拒绝）。"""
        if not self.config.memory.proactive.enabled:
            raise ServiceError(403, "proactive_disabled", "proactive review is disabled")
        from agentbrain.proactive import EVENT_KIND_HUMAN_TURN, PayloadTooLargeError
        from agentbrain.proactive_adapters import _parse_utc_iso

        raw_events = payload.get("events")
        if raw_events is None:
            raw_events = [payload]
        if not isinstance(raw_events, list) or not raw_events:
            raise ServiceError(400, "invalid_request", "events must be a non-empty list or single event object")

        store = self._proactive_store()
        results: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_events):
            if not isinstance(item, dict):
                raise ServiceError(400, "invalid_request", f"events[{idx}] must be an object")
            client = display_client_id(str(item.get("client") or identity.client_id or "").strip())
            session_id = str(item.get("session_id") or "").strip()
            event_id = str(item.get("event_id") or "").strip()
            event_kind = str(item.get("event_kind") or EVENT_KIND_HUMAN_TURN).strip()
            content = str(item.get("content") or "")
            qualifies_nightly = bool(item.get("qualifies_nightly", True))
            meta = item.get("meta") if isinstance(item.get("meta"), dict) else None
            occ_raw = item.get("occurred_at")
            occ_dt = _parse_utc_iso(occ_raw) if occ_raw else None
            if occ_raw and occ_dt is None:
                raise ServiceError(400, "invalid_request", f"events[{idx}].occurred_at must be ISO-8601")

            try:
                res = store.ingest_event(
                    client=client,
                    session_id=session_id,
                    event_id=event_id,
                    event_kind=event_kind,
                    content=content,
                    occurred_at=occ_dt,
                    meta=meta,
                    qualifies_nightly=qualifies_nightly,
                    route="provider",
                )
            except PayloadTooLargeError as exc:
                raise ServiceError(413, "payload_too_large", str(exc)) from exc
            except ValueError as exc:
                raise ServiceError(400, "invalid_request", str(exc)) from exc

            results.append(
                {
                    "accepted": res.accepted,
                    "deduped": res.deduped,
                    "excluded": res.excluded,
                    "event_row_id": res.event_row_id,
                    "turn_seq": res.turn_seq,
                    "completed_human_turns": res.completed_human_turns,
                    "created_job_id": res.created_job_id,
                }
            )

        return {"ok": True, "count": len(results), "results": results}

    def review_cli_event(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """参考用 CLI 引用事件接口（仅作证据，绝不计入人类完成轮次）。"""
        if not self.config.memory.proactive.enabled:
            raise ServiceError(403, "proactive_disabled", "proactive review is disabled")
        from agentbrain.proactive import PayloadTooLargeError
        from agentbrain.proactive_adapters import ingest_cli_reference_event

        session_id = str(payload.get("session_id") or identity.client_id or "cli").strip()
        content = str(payload.get("content") or "")
        event_id = str(payload.get("event_id") or "").strip() or None
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else None
        store = self._proactive_store()
        try:
            res = ingest_cli_reference_event(
                store,
                session_id=session_id,
                content=content,
                event_id=event_id,
                meta=meta,
            )
        except PayloadTooLargeError as exc:
            raise ServiceError(413, "payload_too_large", str(exc)) from exc
        except ValueError as exc:
            raise ServiceError(400, "invalid_request", str(exc)) from exc
        return {"ok": True, **res}

    def review_status(self) -> dict[str, Any]:
        """返回脱敏主动评审调度状态（仅元信息，绝不含任何聊天原文）。"""
        store = self._proactive_store()
        status = store.get_status()
        status["adapters"] = store.list_adapter_cursors()
        runner_st = store.get_adapter_cursor("proactive_runner", "status")
        status["runner"] = runner_st or {
            "last_error": None,
            "unavailable_sources": [],
        }
        status["enabled"] = bool(self.config.memory.proactive.enabled)
        status["ok"] = True
        return status

    def review_tick(self, payload: dict[str, Any]) -> dict[str, Any]:
        """手动触发一次夜间窗口调度检查与可选的 agy IDE 扫描。"""
        if not self.config.memory.proactive.enabled:
            return {"ok": True, "enabled": False, "skipped": True}
        from agentbrain.proactive_adapters import (
            resolve_hermes_statedb_path,
            scan_agy_ide_roots,
            scan_hermes_statedb,
        )

        store = self._proactive_store()
        ide_report = None
        hermes_report = None
        catchup = bool(payload.get("catchup", False))
        if (
            self.config.memory.proactive.agy_ide_enabled
            and self.config.memory.proactive.agy_ide_roots
        ):
            ide_report = scan_agy_ide_roots(
                store,
                self.config.memory.proactive.agy_ide_roots,
                catchup=catchup,
            )
        hermes_db_path = resolve_hermes_statedb_path(self.config)
        if hermes_db_path is not None:
            hermes_report = scan_hermes_statedb(store, hermes_db_path, catchup=catchup)
        tick = store.tick(include_historical=catchup)
        return {
            "ok": True,
            "tick": {
                "windows_checked": tick.windows_checked,
                "windows_skipped_empty": tick.windows_skipped_empty,
                "jobs_created": tick.jobs_created,
                "windows_reopened": tick.windows_reopened,
            },
            "ide": (
                {
                    "roots_scanned": ide_report.roots_scanned,
                    "transcripts_scanned": ide_report.transcripts_scanned,
                    "events_ingested": ide_report.events_ingested,
                    "turns_completed": ide_report.turns_completed,
                    "unavailable_sources": ide_report.unavailable_sources,
                }
                if ide_report is not None
                else None
            ),
            "hermes_statedb": (
                {
                    "available": hermes_report.available,
                    "sessions_scanned": hermes_report.sessions_scanned,
                    "turns_completed": hermes_report.turns_completed,
                    "events_ingested": hermes_report.events_ingested,
                    "events_deduped": hermes_report.events_deduped,
                    "skipped_pre_activation": hermes_report.skipped_pre_activation,
                    "skipped_excluded": hermes_report.skipped_excluded,
                    "last_error": hermes_report.last_error,
                }
                if hermes_report is not None
                else None
            ),
        }

    def review_receipts_ack(
        self,
        payload: dict[str, Any],
        *,
        identity: AuthIdentity,
    ) -> dict[str, Any]:
        """确认已送达的后台评审完成回执。"""
        if not self.config.memory.proactive.enabled:
            return {"ok": True, "acked": 0}
        session_id = str(payload.get("session_id") or "").strip()
        raw_ids = payload.get("receipt_ids")
        if not session_id or not isinstance(raw_ids, list):
            raise ServiceError(400, "invalid_request", "session_id and receipt_ids list are required")
        receipt_ids = [int(rid) for rid in raw_ids if isinstance(rid, int) or (isinstance(rid, str) and rid.isdigit())]
        acked = self._proactive_store().ack_receipts(
            receipt_ids,
            client_id=identity.client_id,
            session_id=session_id,
        )
        return {"ok": True, "acked": acked}


class _BrokerHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        service: BrokerService,
    ) -> None:
        self.service = service
        super().__init__(server_address, handler_cls)


class BrokerHTTPHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理器：所有错误与响应一律返回 UTF-8 JSON。"""

    protocol_version = "HTTP/1.1"
    timeout = 15

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """覆盖标准库默认的 HTML 错误页，确保任何 HTTP 错误都返回 JSON。"""
        self._send_json(code, {"error": message or "http_error", "detail": explain or ""})

    def _read_json_body(self, *, max_bytes: int = 2 * 1024 * 1024) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return {}
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ServiceError(400, "invalid_request", "invalid Content-Length") from exc
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ServiceError(413, "payload_too_large", f"request body exceeds {max_bytes // (1024 * 1024)}MB")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError(400, "invalid_json", f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ServiceError(400, "invalid_json", "JSON body must be an object")
        return data

    def _handle_request(self, method: str) -> None:
        svc: BrokerService = self.server.service  # type: ignore[attr-defined]
        parsed_url = urlparse(self.path)
        path = parsed_url.path

        try:
            if method == "GET" and path == "/healthz":
                self._send_json(200, svc.healthz())
                return

            identity = svc.authenticate(self.headers.get("Authorization"))

            if method == "GET" and path == "/v1/status":
                self._send_json(200, svc.status())
                return
            if method == "GET" and path == "/v1/media/stats":
                self._send_json(200, svc.media_stats())
                return
            if method == "GET" and path == "/v1/review/status":
                self._send_json(200, svc.review_status())
                return
            if method == "GET" and path == "/v1/persona/context":
                qs = parse_qs(parsed_url.query, keep_blank_values=False)
                params: dict[str, Any] = {k: v[-1] for k, v in qs.items() if v}
                self._send_json(200, svc.persona_context(params, can_casual=identity.can_casual))
                return
            if method == "GET" and path == "/v1/impulse/pool":
                qs = parse_qs(parsed_url.query, keep_blank_values=False)
                params = {k: v[-1] for k, v in qs.items() if v}
                self._send_json(200, svc.impulse_pool(params, can_casual=identity.can_casual))
                return
            if method == "GET" and path == "/v1/impulse/world":
                qs = parse_qs(parsed_url.query, keep_blank_values=False)
                params = {k: v[-1] for k, v in qs.items() if v}
                self._send_json(200, svc.impulse_world(params, can_casual=identity.can_casual))
                return
            if method == "GET" and path == "/v1/rhythm":
                qs = parse_qs(parsed_url.query, keep_blank_values=False)
                params = {k: v[-1] for k, v in qs.items() if v}
                self._send_json(200, svc.rhythm(params))
                return

            if method == "POST":
                body_limit = 16 * 1024 * 1024 if path == "/v1/media/save" else 2 * 1024 * 1024
                payload = self._read_json_body(max_bytes=body_limit)
                if path == "/v1/boot":
                    self._send_json(200, svc.boot(payload))
                    return
                if path == "/v1/delta":
                    self._send_json(200, svc.delta(payload))
                    return
                if path == "/v1/search":
                    self._send_json(200, svc.search(payload, client_id=identity.client_id, can_casual=identity.can_casual))
                    return
                if path == "/v1/diary/search":
                    self._send_json(200, svc.search_diary(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/media/save":
                    self._send_json(200, svc.save_media(payload, identity=identity))
                    return
                if path == "/v1/media/search":
                    self._send_json(200, svc.search_media(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/media/delete":
                    self._send_json(200, svc.delete_media(payload, identity=identity))
                    return
                if path == "/v1/persona/context":
                    self._send_json(200, svc.persona_context(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/impulse/curate":
                    self._send_json(200, svc.impulse_curate(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/impulse/explore":
                    self._send_json(200, svc.impulse_explore(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/impulse/next":
                    self._send_json(200, svc.impulse_next(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/impulse/sent":
                    self._send_json(200, svc.impulse_sent(payload))
                    return
                if path == "/v1/impulse/feedback":
                    self._send_json(200, svc.impulse_feedback(payload))
                    return
                if path == "/v1/impulse/thread":
                    self._send_json(200, svc.impulse_thread(payload))
                    return
                if path == "/v1/read":
                    self._send_json(200, svc.read_note(payload, can_casual=identity.can_casual))
                    return
                if path == "/v1/note":
                    self._send_json(200, svc.get_note(payload))
                    return
                if path == "/v1/write":
                    self._send_json(200, svc.write_note(payload, identity=identity))
                    return
                if path == "/v1/handoff":
                    self._send_json(200, svc.handoff(payload, identity=identity))
                    return
                if path == "/v1/diary":
                    self._send_json(200, svc.diary(payload, identity=identity))
                    return
                if path == "/v1/review/events":
                    self._send_json(200, svc.review_events(payload, identity=identity))
                    return
                if path == "/v1/review/cli-event":
                    self._send_json(200, svc.review_cli_event(payload, identity=identity))
                    return
                if path == "/v1/review/tick":
                    self._send_json(200, svc.review_tick(payload))
                    return
                if path == "/v1/review/receipts/ack":
                    self._send_json(200, svc.review_receipts_ack(payload, identity=identity))
                    return
                if path == "/v1/notices/ack":
                    self._send_json(200, svc.notices_ack(payload))
                    return

            self._send_json(404, {"error": "not_found", "path": path})
        except AuthError as exc:
            self._send_json(exc.status_code, {"error": exc.error, "detail": exc.detail})
        except BatchValidationError as exc:
            self._send_json(400, {"error": "invalid_request", "detail": str(exc)})
        except ServiceError as exc:
            self._send_json(exc.status_code, {"error": exc.error, "detail": exc.detail})
        except Exception as exc:
            _logger.exception("Unhandled error in %s %s", method, path)
            self._send_json(500, {"error": "internal_error", "detail": str(exc)})

    def do_GET(self) -> None:
        self._handle_request("GET")

    def do_POST(self) -> None:
        self._handle_request("POST")


def create_http_server(
    config: AppConfig,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    tokens_path: Path | None = None,
) -> _BrokerHTTPServer:
    """创建已绑定端口的 HTTP 服务实例（端口占用时抛出明确 OSError）。"""
    bind_port = port if port is not None else config.broker.port
    service = BrokerService(config, tokens_path=tokens_path)
    return _BrokerHTTPServer((host, bind_port), BrokerHTTPHandler, service)


def run_http_server(
    config: AppConfig,
    *,
    host: str = "127.0.0.1",
    port: int | None = None,
    tokens_path: Path | None = None,
) -> int:
    """启动 HTTP 服务并支持 Ctrl+C 干净退出；端口占用时打印清晰错误。"""
    bind_port = port if port is not None else config.broker.port
    try:
        httpd = create_http_server(config, host=host, port=bind_port, tokens_path=tokens_path)
    except OSError as exc:
        print(f"ERROR: 无法绑定 {host}:{bind_port}（可能端口已被占用）: {exc}")
        return 1

    try:
        from agentbrain.agy_rules import sync_agy_rules

        _agy = sync_agy_rules(config)
        if _agy.get("changed"):
            print(f"agy 规则文件已刷新：{_agy['path']} ({_agy['chars']} 字)")
    except Exception as _exc:  # 绝不能因为写规则文件失败而拖死服务
        print(f"WARN: agy 规则同步失败（忽略）：{_exc}")

    from agentbrain.proactive_runner import ProactiveRunner

    runner = ProactiveRunner(config, write_lock=httpd.service._write_lock)
    runner_started = runner.start()
    if runner_started:
        print("AgentBrain proactive background runner started")
    print(f"AgentBrain HTTP server listening on http://{host}:{bind_port} (profile={config.memory.profile})")
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nShutting down AgentBrain HTTP server...")
    finally:
        runner.stop()
        httpd.shutdown()
        httpd.server_close()
    return 0
