"""Stage 2 受限输出校验、冲突检测、幂等去重与 Vault 投影模块。"""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from agentbrain.acl import display_client_id
from agentbrain.atomic import atomic_write_text
from agentbrain.config import AppConfig
from agentbrain.diary import (
    DiaryGateError,
    append_diary,
    diary_day_file,
    diary_rel_path,
    normalize_diary_author,
    normalize_diary_kind,
    strip_wander_prefix,
)
from agentbrain.handoff import handoff_path, read_handoff, upsert_handoff
from agentbrain.impulse import invalidate_impulses_by_retraction, resolve_impulse_persona
from agentbrain.index import reindex
from agentbrain.proactive import ClaimedJob, LeaseMismatchError, ProactiveStore, StoredEvent
from agentbrain.box import BOX_REL, DEFAULT_BOX_TEXT, append_outbox, box_path, mark_received
from agentbrain.proactive_clock import Clock, SystemClock, ensure_utc
from agentbrain.retrieve import search_notes

_LOGGER = logging.getLogger(__name__)

MANAGED_START = "<!-- agentbrain:managed:start -->"
MANAGED_END = "<!-- agentbrain:managed:end -->"

COGNITION_OP_TYPES = frozenset({
    "tension_capture",
    "lens_upsert",
    "lens_split",
    "axiom_crystallize",
})

ALLOWED_OP_TYPES = frozenset({
    "longterm_upsert",
    "project_update",
    "hot_update",
    "handoff_upsert",
    "diary_append",
    # BOX.md（交换小东西的盒子）：收件打勾、发件追加；保险柜永不读写
    "box_send",
    "box_receive",
    *COGNITION_OP_TYPES,
})

VALID_FACT_KINDS = frozenset({"observed", "inferred"})
_CIRCULAR_PROVENANCE_PREFIXES = (
    "diary:",
    "state:",
    "wander:",
    "recent_diary:",
    "today_diary:",
    "my_state:",
)
_INFERRED_SECTION_PREFIX = "[印象/待印证] "
_AUTO_SELF_EVENT_RE = re.compile(r"^\s*(?:User:\s*)?\[内部触发")

_LONGTERM_DIRS: dict[str, str] = {
    "fact": "20_LongTerm/Facts",
    "decision": "20_LongTerm/Decisions",
    "entity": "20_LongTerm/Entities",
    "state": "20_LongTerm/Entities",
    "moc": "20_LongTerm/MOC",
}

_FORBIDDEN_NAMES = frozenset({
    "soul.md",
    "user.md",
    "rules.md",
    "gemini.md",
    "memory.yaml",
    "broker.yaml",
    "tokens.yaml",
    "box.md",
})

_FORBIDDEN_DIRS = ("30_Diary", "90_Archive", ".git", ".obsidian")
_SAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')
_TITLE_SEP_RE = re.compile(r'[：:，,（）()、/\\*?"<>|\x00-\x1f\s]+')
_MULTI_DASH_RE = re.compile(r"-{2,}")
_EVIDENCE_LEVELS = frozenset({"report", "delivered", "verified"})
_EVIDENCE_RANK: dict[str, int] = {"report": 0, "delivered": 1, "verified": 2}
_SEQ_PREFIX_BY_TYPE: dict[str, str] = {"fact": "FACT", "decision": "ADR", "project": "PROJ"}
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_DIARY_LINE_RE = re.compile(
    r"^-\s*\[\d{2}:\d{2}:\d{2}\](?:\s*\((?:[A-Za-z][A-Za-z0-9_.:-]{0,31}|事发[:：]\s*[^)]+)\))*\s+(.*)$"
)
_PROJECT_EV_LINE_RE = re.compile(r"(?im)^\s*(?:evidence_level|verification_status)\s*:\s*.*$")
_SECTION_KEY_COMMENT_RE = re.compile(r"^<!--\s*section_key:\s*(.+?)\s*-->$")
_FACT_KIND_COMMENT_RE = re.compile(r"^<!--\s*fact_kind:\s*(.+?)\s*-->$")
_DEPRECATED_LINE_PREFIX = "> 已废止（"
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")

MAX_BATCH_OPS = 25
MAX_LONGTERM_CHARS = 16000
MAX_PROJECT_MANAGED_CHARS = 8000
MAX_HANDOFF_SUMMARY_CHARS = 2000
MAX_DIARY_CHARS = 4000
# BOX.md 单条：内容不要太长，那是「小纸条」不是正文
MAX_BOX_ITEM_CHARS = 300
MAX_BOX_NOTE_CHARS = 120
MAX_SOURCE_REFS = 40
MAX_DEPRECATED_LINES = 2
MAX_DEPRECATED_SNIPPET_CHARS = 200
SECTION_SIMILARITY_THRESHOLD = 0.62
MAX_SUMMARY_CHARS = 120
DERIVED_SUMMARY_CHARS = 100


class BatchValidationError(ValueError):
    """模型输出批次校验失败（拒绝整批，零写入）。"""


class ConflictError(RuntimeError):
    """目标文件哈希与 expected_hash / 读取快照不一致，拒绝覆盖手改内容。"""


@dataclass(frozen=True)
class ApplySummary:
    """一次受限输出投影的结果摘要。"""

    outcome: str
    applied_count: int
    skipped_dedupe_count: int
    reindexed: bool
    operations: list[dict[str, Any]]
    post_write_hashes: dict[str, str] = field(default_factory=dict)
    diary_rate_limited_count: int = 0


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_note_title(title: str) -> str:
    """规范化新建笔记标题：标点与空白统一为单连字符，保留中文，主体截断至 20 字。"""
    cleaned = _TITLE_SEP_RE.sub("-", str(title or "").strip())
    cleaned = _MULTI_DASH_RE.sub("-", cleaned).strip("-.")
    if len(cleaned) > 20:
        cleaned = cleaned[:20].rstrip("-.")
    return cleaned if cleaned else "note"


def _sanitize_filename(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("-", str(name or "").strip()).strip().strip(".")
    return cleaned[:80] if cleaned else "note"


def _resolve_note_date_compact(op: dict[str, Any], job: ClaimedJob, clock: Clock) -> str:
    """确定性解析新建笔记日期（YYYYMMDD）：op.event_date -> job.window_id -> 当天本地日期。"""
    for raw in (op.get("event_date"), job.window_id):
        s = str(raw or "").strip()
        if s:
            try:
                return dt.date.fromisoformat(s[:10]).strftime("%Y%m%d")
            except ValueError:
                continue
    return clock.to_local(clock.now_utc()).strftime("%Y%m%d")


def _format_seq(seq: int) -> str:
    """格式化序号：两位补零（07、12），达到 100 起三位（100）。"""
    return f"{max(1, int(seq)):02d}"


def _allocate_next_seq(config: AppConfig, note_type: str) -> int:
    """在写入锁内扫描**本目录**的同前缀文件，取最大序号 + 1。

    只看活目录、不看 90_Archive：归档是「这一条退役了」，编号跟着它一起退役，
    否则归档一份旧 ADR-01 就会让新笔记的编号从 07 起步（实测用户把 Decisions
    重排成 01–04 之后，扫描归档会算出 07）。
    """
    prefix = _SEQ_PREFIX_BY_TYPE.get(str(note_type or "").strip().lower())
    if not prefix:
        return 1
    pat = re.compile(rf"^{re.escape(prefix)}-(\d+)(?:-|$)", re.IGNORECASE)
    max_seq = 0

    seq_dir = _LONGTERM_DIRS.get(str(note_type or "").strip().lower())
    if not seq_dir:
        # project 不在 _LONGTERM_DIRS 里（它走 project_update 的专用路径）
        seq_dir = "20_LongTerm/Projects" if str(note_type or "").strip().lower() == "project" else ""
    if not seq_dir:
        return 1
    target_dir = config.profile_dir / seq_dir
    if not target_dir.exists() or target_dir.is_symlink():
        return 1

    scan_paths: list[Path] = []
    scan_paths.extend(target_dir.glob(f"{prefix}-*.md"))
    scan_paths.extend(target_dir.glob(f"{prefix.lower()}-*.md"))

    seen_files: set[Path] = set()
    for md in scan_paths:
        if md in seen_files or md.is_symlink():
            continue
        seen_files.add(md)
        m = pat.match(md.stem)
        if not m:
            continue
        digits = m.group(1)
        val = int(digits)
        # 跳过旧式 8 位日期前缀（YYYYMMDD），避免污染两位/三位序号序列
        if len(digits) == 8 and 19000101 <= val <= 29991231:
            continue
        if val > max_seq:
            max_seq = val
    return max_seq + 1


def _build_new_note_filename(
    note_type: str,
    title: str,
    date_ymd: str = "",
    *,
    seq: int | None = None,
) -> str:
    """按统一命名规范构造新建文件名（fact/decision 使用序号，state 固定 STATE.md，project 保留中文与空格）。"""
    nt = str(note_type or "").strip().lower()
    if nt == "state":
        return "STATE.md"
    norm = normalize_note_title(title)
    if nt == "fact":
        return f"FACT-{_format_seq(seq if seq is not None else 1)}-{norm}.md"
    if nt == "decision":
        return f"ADR-{_format_seq(seq if seq is not None else 1)}-{norm}.md"
    if nt == "entity":
        return f"ENTITY-{norm}.md"
    if nt == "moc":
        return f"MOC-{norm}.md"
    if nt == "project":
        clean = _sanitize_filename(title)
        if clean.upper().startswith("PROJ-"):
            return f"{clean}.md"
        return f"PROJ-{_format_seq(seq if seq is not None else 1)}-{clean}.md"
    if nt == "work":
        return f"WORK-{date_ymd}-{norm}.md"
    return f"{norm}.md"


def _resolve_project_note_rel(config: AppConfig, project: str) -> tuple[str, str]:
    """解析项目页路径：`PROJ-<NN>-<项目名>.md`，按「项目名」复用，换序号不影响命中。

    兼容迁移前的两种旧名：`<项目名>.md` 与 `PROJ-<项目名>.md`。
    """
    clean = _sanitize_filename(project)
    for legacy_name in (f"{clean}.md", f"PROJ-{clean}.md"):
        rel = f"20_LongTerm/Projects/{legacy_name}"
        target = _assert_safe_profile_subpath(config, rel)
        if target.exists():
            return rel, Path(legacy_name).stem

    proj_root = config.profile_dir / "20_LongTerm" / "Projects"
    if proj_root.exists() and not proj_root.is_symlink():
        pat = re.compile(r"^PROJ-(\d+)-(.+)$", re.IGNORECASE)
        best: tuple[int, str] | None = None
        for md in sorted(proj_root.glob("PROJ-*.md")):
            if md.is_symlink():
                continue
            m = pat.match(md.stem)
            if not m or m.group(2).strip() != clean:
                continue
            seq = int(m.group(1))
            if best is None or seq < best[0]:
                best = (seq, md.stem)
        if best is not None:
            return f"20_LongTerm/Projects/{best[1]}.md", best[1]

    stem = f"PROJ-{_format_seq(_allocate_next_seq(config, 'project'))}-{clean}"
    rel = f"20_LongTerm/Projects/{stem}.md"
    _assert_safe_profile_subpath(config, rel)
    return rel, stem


def _assert_no_symlink_escape(config: AppConfig, rel_path: str) -> Path:
    """校验相对路径无目录穿越与符号链接逃逸（适用于所有受管写入路径含日记与 handoff）。"""
    raw = str(rel_path or "").strip()
    if not raw or Path(raw).is_absolute() or ":" in raw:
        raise BatchValidationError(f"非法相对路径: {rel_path!r}")
    parts = Path(raw).parts
    if any(p in ("..", ".", "") for p in parts):
        raise BatchValidationError(f"路径包含非法片段: {rel_path!r}")

    profile_root = config.profile_dir.resolve()
    if config.profile_dir.exists() and config.profile_dir.is_symlink():
        raise BatchValidationError("禁止通过符号链接 profile 目录写入")

    cur = config.profile_dir
    for part in parts:
        cur = cur / part
        if cur.exists() and cur.is_symlink():
            raise BatchValidationError(f"禁止通过符号链接写入: {rel_path!r}")

    candidate = config.profile_dir / Path(*parts)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(profile_root):
        raise BatchValidationError(f"目标路径逃逸出 profile 目录: {rel_path!r}")
    return candidate


def _assert_safe_profile_subpath(
    config: AppConfig,
    rel_path: str,
    *,
    check_naming: bool = False,
) -> Path:
    """严格校验普通受限写入路径：禁止身份/配置/归档/日记直写与符号链接逃逸；新建写入时可选校验 20_LongTerm 命名契约。"""
    candidate = _assert_no_symlink_escape(config, rel_path)
    parts = Path(str(rel_path).strip()).parts
    lower_name = parts[-1].lower()
    if lower_name in _FORBIDDEN_NAMES:
        raise BatchValidationError(f"禁止写入受保护文件: {rel_path!r}")
    if any(parts[0].lower() == d.lower() for d in _FORBIDDEN_DIRS):
        raise BatchValidationError(f"禁止直接写入受限目录: {rel_path!r}")
    if check_naming and not candidate.exists():
        from agentbrain.links import validate_longterm_filename

        try:
            validate_longterm_filename(rel_path, config=config)  # type: ignore[call-arg]
        except TypeError:
            validate_longterm_filename(rel_path)
    return candidate


def _normalize_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _canonical_event_ref(ev: StoredEvent) -> str:
    return f"{ev.client}:{ev.session_id}:{ev.event_id}"


def _is_autonomous_self_event(ev: StoredEvent) -> bool:
    if isinstance(ev.meta, dict) and ev.meta.get("autonomous_opener") is True:
        return True
    return bool(_AUTO_SELF_EVENT_RE.match(str(ev.content or "")))


def _resolve_optional_human_refs(
    raw_refs: Any,
    events: list[StoredEvent],
) -> tuple[list[str], list[str], list[StoredEvent]]:
    """为认知编译操作（COGNITION_OP_TYPES）做非阻塞溯源匹配：提取当前批次中真实存在的真人事件引用。"""
    refs = _normalize_str_list(raw_refs)
    if not refs or not events:
        return refs, [], []

    by_canonical: dict[str, StoredEvent] = {}
    by_event_id: dict[str, list[StoredEvent]] = {}
    for ev in events:
        by_canonical[_canonical_event_ref(ev)] = ev
        by_event_id.setdefault(ev.event_id, []).append(ev)

    valid_human_refs: list[str] = []
    matched: list[StoredEvent] = []
    seen_canonical: set[str] = set()
    for ref in refs:
        low = ref.lower()
        if any(low.startswith(p) for p in _CIRCULAR_PROVENANCE_PREFIXES):
            continue
        ev = by_canonical.get(ref)
        if ev is None:
            candidates = by_event_id.get(ref, [])
            if len(candidates) == 1:
                ev = candidates[0]
        if ev is None:
            continue
        c_ref = _canonical_event_ref(ev)
        if c_ref not in seen_canonical:
            seen_canonical.add(c_ref)
            matched.append(ev)
            if (ev.countable or ev.event_kind == "human_turn") and not _is_autonomous_self_event(ev):
                valid_human_refs.append(c_ref)
    return refs, sorted(valid_human_refs), matched


def _resolve_source_refs(
    raw_refs: Any,
    events: list[StoredEvent],
    op_idx: int,
    op_type: str,
) -> tuple[list[str], list[str], list[StoredEvent]]:
    """强制校验 source_refs 非空且全部真实存在于当前事件批次中。"""
    refs = _normalize_str_list(raw_refs)
    if not refs:
        raise BatchValidationError(f"operation[{op_idx}] {op_type} 必须提供非空 source_refs")

    by_canonical: dict[str, StoredEvent] = {}
    by_event_id: dict[str, list[StoredEvent]] = {}
    for ev in events:
        by_canonical[_canonical_event_ref(ev)] = ev
        by_event_id.setdefault(ev.event_id, []).append(ev)

    matched: list[StoredEvent] = []
    canonical_out: list[str] = []
    seen_canonical: set[str] = set()
    for ref in refs:
        ev = by_canonical.get(ref)
        if ev is None:
            candidates = by_event_id.get(ref, [])
            if len(candidates) > 1:
                raise BatchValidationError(
                    f"operation[{op_idx}] source_refs 包含跨会话歧义引用 {ref!r}，请使用 client:session_id:event_id"
                )
            if len(candidates) == 1:
                ev = candidates[0]
        if ev is None:
            raise BatchValidationError(
                f"operation[{op_idx}] source_refs 引用了不存在于当前批次的事件: {ref!r}"
            )
        c_ref = _canonical_event_ref(ev)
        if c_ref not in seen_canonical:
            seen_canonical.add(c_ref)
            canonical_out.append(c_ref)
            matched.append(ev)

    return refs, sorted(canonical_out), matched


def _has_source_validation_evidence(matched_events: list[StoredEvent]) -> bool:
    """仅当被引用源事件中存在真实工具/测试验证证据时才允许 verified 级别。"""
    for ev in matched_events:
        if ev.meta.get("verified") is True or ev.meta.get("verification_passed") is True:
            return True
        if ev.event_kind == "reference_only" and ev.meta.get("tool_status") in ("passed", "verified", "ok"):
            return True
    return False


def _resolve_evidence_level(
    raw_level: Any,
    matched_events: list[StoredEvent],
    op_idx: int,
) -> str:
    ev_level = str(raw_level or "report").strip().lower()
    if ev_level not in _EVIDENCE_LEVELS:
        # 模型常自造词（inferred/probable…）。降级成 report 比让整批作废划算：
        # 一次枚举写错不该丢掉这一批对话的全部结论。
        ev_level = "report"
    if ev_level == "verified" and not _has_source_validation_evidence(matched_events):
        return "report"
    return ev_level


def _trusted_source_and_domain(
    config: AppConfig,
    matched_events: list[StoredEvent],
) -> tuple[str, str]:
    """从可信源事件身份推导对外展示 source (hermes/antigravity) 与 domain，绝不由模型自填。"""
    raw_client = matched_events[0].client if matched_events else "proactive"
    clean = str(raw_client or "").strip()
    lower = clean.lower()
    if lower == "hermes" or lower.startswith("hermes:"):
        display_source = "hermes"
    elif lower in ("antigravity", "agy_ide", "agy_cli") or lower.startswith("agy"):
        display_source = "antigravity"
    else:
        display_source = display_client_id(clean) or "proactive"

    domain = "work"
    for key in (clean, display_source):
        cfg = config.memory.clients.get(key)
        if isinstance(cfg, dict) and cfg.get("domain"):
            domain = str(cfg["domain"])
            break
    return display_source, domain


def _parse_frontmatter_and_body(text: str) -> tuple[dict[str, Any], str]:
    """解析 Markdown YAML frontmatter 与正文。"""
    if text.startswith("---\n") or text.startswith("---\r\n"):
        lines = text.splitlines(keepends=True)
        end_idx = None
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                end_idx = i
                break
        if end_idx is not None:
            fm_raw = "".join(lines[1:end_idx])
            body = "".join(lines[end_idx + 1 :])
            try:
                parsed = yaml.safe_load(fm_raw)
                if isinstance(parsed, dict):
                    return dict(parsed), body
            except yaml.YAMLError:
                pass
    return {}, text


def _dump_frontmatter(fm: dict[str, Any]) -> str:
    dumped = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{dumped}\n---\n"


def _extract_managed_block(text: str) -> str | None:
    s_idx = text.find(MANAGED_START)
    e_idx = text.find(MANAGED_END)
    if s_idx != -1 and e_idx != -1 and e_idx > s_idx:
        return text[s_idx + len(MANAGED_START) : e_idx].strip()
    return None


def _merge_managed_block(
    existing_text: str | None,
    *,
    default_header: str,
    managed_body: str,
) -> str:
    """仅替换受管块内文本，完整保留受管块之外的所有手工内容与 frontmatter。"""
    block = f"{MANAGED_START}\n{managed_body.strip()}\n{MANAGED_END}"
    if existing_text is None:
        return f"{default_header}{block}\n"

    start_idx = existing_text.find(MANAGED_START)
    end_idx = existing_text.find(MANAGED_END)
    if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
        before = existing_text[:start_idx]
        after = existing_text[end_idx + len(MANAGED_END) :]
        return f"{before}{block}{after}"

    sep = "\n\n" if existing_text and not existing_text.endswith("\n\n") else ""
    if existing_text and not existing_text.endswith("\n"):
        sep = "\n\n"
    return f"{existing_text}{sep}{block}\n"


def _find_existing_fact_key_path(config: AppConfig, fact_key: str) -> str | None:
    """按 fact_key 在 20_LongTerm 下查找已有槽位笔记，避免仅按标题新建重复文件。"""
    lt_dir = config.profile_dir / "20_LongTerm"
    if not lt_dir.exists() or lt_dir.is_symlink():
        return None
    for md in sorted(lt_dir.rglob("*.md")):
        if md.name == "_Overview.md" or md.is_symlink():
            continue
        try:
            rel = md.relative_to(config.profile_dir).as_posix()
            _assert_safe_profile_subpath(config, rel)
        except Exception:
            continue
        fm, _ = _parse_frontmatter_and_body(md.read_text(encoding="utf-8", errors="replace"))
        if str(fm.get("fact_key") or "").strip() == fact_key:
            return rel
    return None


def _find_merge_target_path(
    config: AppConfig,
    merge_into: str,
    *,
    sub_dir: str | None = None,
) -> str | None:
    """按 merge_into（标题或文件名）在 20_LongTerm（或指定子目录）下查找目标合并笔记。"""
    raw = str(merge_into or "").strip()
    if not raw:
        return None
    lt_dir = config.profile_dir / (sub_dir or "20_LongTerm")
    if not lt_dir.exists() or lt_dir.is_symlink():
        return None
    target_stem = raw[:-3] if raw.lower().endswith(".md") else raw
    norm_target = normalize_note_title(target_stem)
    norm_match: str | None = None

    for md in sorted(lt_dir.rglob("*.md")):
        if md.name == "_Overview.md" or md.is_symlink():
            continue
        try:
            rel = md.relative_to(config.profile_dir).as_posix()
            _assert_safe_profile_subpath(config, rel)
        except Exception:
            continue
        fm, _ = _parse_frontmatter_and_body(md.read_text(encoding="utf-8", errors="replace"))
        fm_title = str(fm.get("title") or "").strip()
        if rel == raw or md.name == raw or md.stem == target_stem or fm_title == target_stem:
            return rel
        if norm_match is None and fm_title and normalize_note_title(fm_title) == norm_target:
            norm_match = rel
    return norm_match


# fact 未显式给 merge_into 时，按 section_key 首段路由到大类页。
# 复盘模型常漏 merge_into（实测把「工具.模型接入」写成新开 FACT-04），
# 而 ADR-13 的口径是「Facts 收进三本大类页，装不下才新开」。
_SECTION_ROOT_TO_PAGE = {
    # review_system.md 允许的 8 个顶层 section_key 一律并进三本大类页
    "工作": "工作",
    "工具": "工作",
    "桌面": "工作",
    "通道": "工作",
    "自主行动": "工作",
    "记忆系统": "工作",
    "人格": "工作",
    "环境": "工作",
    "设备": "工作",
    "日常": "日常",
    "生活": "日常",
    "健康": "日常",
    "作息": "日常",
    "创意": "创意",
    "灵感": "创意",
    "创作": "创意",
}


def _find_section_root_target(config: AppConfig, note_type: str, section_key: Any) -> str | None:
    """fact 未给 merge_into 时，按 ``section_key`` 首段（如 工具.模型接入）在 20_LongTerm/Facts 下路由到大类页。"""
    if str(note_type or "").strip().lower() != "fact":
        return None
    raw = str(section_key or "").strip()
    if not raw:
        return None
    root = re.split(r"[.。·/]", raw, maxsplit=1)[0].strip()
    page = _SECTION_ROOT_TO_PAGE.get(root)
    if not page:
        return None
    return _find_merge_target_path(config, page, sub_dir="20_LongTerm/Facts")


def _resolve_merge_route(
    config: AppConfig,
    note_type: str,
    merge_into: Any,
    section_key: Any,
) -> str | None:
    """merge_into 与 section_key 首段都命中 fact 大类页但不一致时，以 section_key 首段为准。

    实测复盘模型把「工具.win-fast-exec」配上 merge_into=创意，工具事实被塞进创意页；
    section_key 首段是硬归属（工具→工作），冲突时以它为准。
    """
    merge_rel = _find_merge_target_path(config, str(merge_into)) if merge_into else None
    root_rel = _find_section_root_target(config, note_type, section_key)
    if root_rel is not None and merge_rel is not None and root_rel != merge_rel:
        return root_rel
    return merge_rel or root_rel


def _find_exact_title_target_path(config: AppConfig, note_type: str, title: str) -> str | None:
    """按标题/stem 精确匹配同目录下的既有笔记（entity/moc/state 亦匹配目标标准文件名）。"""
    clean_title = str(title or "").strip()
    if not clean_title:
        return None
    sub_dir = config.profile_dir / _LONGTERM_DIRS[note_type]
    if not sub_dir.exists() or sub_dir.is_symlink():
        return None
    sanitized = _sanitize_filename(clean_title)
    expected_name = (
        _build_new_note_filename(note_type, clean_title)
        if note_type in ("entity", "moc", "state")
        else None
    )
    for md in sorted(sub_dir.glob("*.md")):
        if md.name == "_Overview.md" or md.is_symlink():
            continue
        try:
            rel = md.relative_to(config.profile_dir).as_posix()
            _assert_safe_profile_subpath(config, rel)
        except Exception:
            continue
        if md.stem == clean_title or md.stem == sanitized:
            return rel
        if expected_name and md.name == expected_name:
            return rel
        fm, _ = _parse_frontmatter_and_body(md.read_text(encoding="utf-8", errors="replace"))
        if str(fm.get("title") or "").strip() == clean_title:
            return rel
    return None


def _merge_str_list_ordered(
    existing: Any,
    incoming: list[str],
    *,
    limit: int | None = None,
) -> list[str]:
    """合并字符串列表：去重、保序；超限时保留最新 limit 条。"""
    base = _normalize_str_list(existing) if isinstance(existing, list) else []
    seen = set(base)
    out = list(base)
    for item in incoming:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    if limit is not None and len(out) > limit:
        out = out[-limit:]
    return out


def _higher_evidence_level(existing: Any, incoming: str) -> str:
    cur = str(existing or "").strip().lower()
    inc = str(incoming or "report").strip().lower()
    if cur not in _EVIDENCE_RANK:
        return inc if inc in _EVIDENCE_RANK else "report"
    if inc not in _EVIDENCE_RANK:
        return cur
    return inc if _EVIDENCE_RANK[inc] >= _EVIDENCE_RANK[cur] else cur


@dataclass
class _ManagedSection:
    """受管块中的单个 ### 小节，含可选的稳定槽位键 section_key 与事实层级 fact_kind。"""

    heading: str
    body: str
    section_key: str | None = None
    fact_kind: str | None = None


def _normalize_section_key(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if not s:
        return None
    # 防止换行或注释结束符破坏 HTML 注释标记
    s = " ".join(s.replace("-->", "").split())
    return s or None


# section_key 顶层受控词表：命中「同 key 就地更新」的前提是 key 空间收敛。
# 审计实测：45 篇 ADR 用了 43 个不同 key（通道一个主题长出 7 个 key），
# 就地更新永远不命中，于是每次复盘都在新建文件。这里锁住顶层，
# 让新 key 只能落在既有大类下；方面层（点号后）仍留给模型自由命名。
# 清单里保留了历史遗留顶层，避免既有笔记在下次更新时被拒。
SECTION_KEY_ROOTS: frozenset[str] = frozenset(
    {
        # 推荐使用（提示词里给出的口径）
        "记忆系统",
        "通道",
        "自主行动",
        "人格",
        "工具",
        "桌面",
        "工作",
        "日常",
        "创意",
        "环境",
        "设备",
        "状态",
        # 历史遗留，兼容存量笔记；新内容不要再用
        "记忆结构",
        "消息通道",
        "通信",
        "交换",
        "声音",
        "远程接入",
        "桌面控制",
        "Hermes",
    }
)


def _assert_section_key_root(
    op_idx: int,
    section_key: str | None,
    *,
    note_type: str = "",
    scope: str = "global",
    config: AppConfig | None = None,
) -> None:
    """校验 section_key 顶层是否在受控词表（或当前配置的人格名）内。

    只约束 `scope=global` 的长期笔记：项目页内的小节 key 归项目自己的域名
    （如 `galaxy.rock`），`state` 走固定槽位（`状态.现在` / `状态.这几天`），
    这两类不受词表约束。
    """
    if not section_key:
        return
    if scope == "project" or note_type == "state":
        return
    root = section_key.split(".", 1)[0].strip()
    if root in SECTION_KEY_ROOTS:
        return
    if config is not None:
        agent_name = str(resolve_impulse_persona(config).get("agent_name") or "").strip()
        if agent_name and agent_name != "Assistant" and root.lower() == agent_name.lower():
            return
    raise BatchValidationError(
        f"operation[{op_idx}] section_key 顶层大类 {root!r} 不在受控词表内；"
        f"可用：{sorted(SECTION_KEY_ROOTS)}。若确实开不出合适的大类，省略 section_key 与标题内的点号。"
    )


def _normalize_summary(raw: Any, *, max_chars: int = MAX_SUMMARY_CHARS) -> str | None:
    s = " ".join(str(raw or "").split()).strip()
    if not s:
        return None
    if len(s) <= max_chars:
        return s
    return s[: max(1, max_chars - 1)].rstrip() + "…"


def _derive_note_summary(content: str, max_chars: int = DERIVED_SUMMARY_CHARS) -> str:
    """未显式提供 summary 时，从正文派生首句摘要（截断至 max_chars 字）。"""
    first = ""
    for raw_line in str(content or "").splitlines():
        line = raw_line.strip()
        if (
            not line
            or line.startswith("#")
            or line.startswith("<!--")
            or line.startswith("evidence_level:")
            or line.startswith(_DEPRECATED_LINE_PREFIX)
        ):
            continue
        if line.startswith(("- ", "* ")):
            line = line[2:].strip()
        if line:
            first = line
            break
    if not first:
        first = " ".join(str(content or "").split()).strip()
    if not first:
        return ""
    m = re.search(r"[。！？!?]|(?<!\d)\.(?=\s|$)", first)
    if m and m.start() > 0:
        first = first[: m.end()].strip()
    first = " ".join(first.split())
    if len(first) <= max_chars:
        return first
    return first[: max(1, max_chars - 1)].rstrip() + "…"


def _title_bigrams(title: str) -> set[str]:
    """对规范化后的标题提取 CJK 二元组（及长度>=2 的 ASCII 词）用于相似度匹配。"""
    norm = normalize_note_title(title).lower()
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(norm):
        if len(run) == 1:
            grams.add(run)
        else:
            for i in range(len(run) - 1):
                grams.add(run[i : i + 2])
    for tok in _ASCII_TOKEN_RE.findall(norm):
        if len(tok) >= 2:
            grams.add(tok)
    return grams


def _title_jaccard(a: str, b: str) -> float:
    ga = _title_bigrams(a)
    gb = _title_bigrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _split_section_body_and_deprecated(body: str) -> tuple[str, list[str]]:
    """把小节正文拆分为现行正文与末尾的「> 已废止（...）」历史行列表。"""
    active_lines: list[str] = []
    deprecated_lines: list[str] = []
    for raw_line in str(body or "").splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(_DEPRECATED_LINE_PREFIX):
            deprecated_lines.append(stripped)
        else:
            active_lines.append(raw_line.rstrip())
    return "\n".join(active_lines).strip(), deprecated_lines


def _parse_managed_sections(
    managed_text: str | None,
) -> tuple[str, list[_ManagedSection], list[str]]:
    """把受管区块拆分为：前置概要 preamble、有序 ### 小节列表、末尾 ## 关联 链接行列表。

    `## 来源`（会话出处）小节也按链接行处理，和 `## 关联` 合并返回——
    它同样只会在受管块末尾追加，不需要单独的手术。
    """
    if not managed_text or not managed_text.strip():
        return "", [], []
    preamble_lines: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    link_lines: list[str] = []
    mode = "preamble"

    for raw_line in managed_text.splitlines():
        stripped = raw_line.strip()
        if re.match(r"^##\s+关联\s*$", stripped) or re.match(r"^##\s+来源\s*$", stripped):
            mode = "links"
            continue
        m_sec = re.match(r"^###\s+(.+?)\s*$", stripped)
        if m_sec and mode != "links":
            mode = "section"
            sections.append((m_sec.group(1).strip(), []))
            continue
        if mode == "links":
            if stripped:
                link_lines.append(raw_line.rstrip())
        elif mode == "section":
            sections[-1][1].append(raw_line.rstrip())
        else:
            preamble_lines.append(raw_line.rstrip())

    preamble = "\n".join(preamble_lines).strip()
    clean_sections: list[_ManagedSection] = []
    for h, lines in sections:
        sec_key: str | None = None
        sec_fk: str | None = None
        body_lines: list[str] = []
        in_meta_head = True
        for ln in lines:
            stripped_ln = ln.strip()
            if in_meta_head and not stripped_ln:
                continue
            if in_meta_head:
                m_key = _SECTION_KEY_COMMENT_RE.match(stripped_ln)
                if m_key and sec_key is None:
                    sec_key = _normalize_section_key(m_key.group(1))
                    continue
                m_fk = _FACT_KIND_COMMENT_RE.match(stripped_ln)
                if m_fk and sec_fk is None:
                    fk_val = m_fk.group(1).strip().lower()
                    if fk_val in VALID_FACT_KINDS:
                        sec_fk = fk_val
                    continue
                in_meta_head = False
            body_lines.append(ln)
        clean_sections.append(
            _ManagedSection(
                heading=h,
                body="\n".join(body_lines).strip(),
                section_key=sec_key,
                fact_kind=sec_fk,
            )
        )
    return preamble, clean_sections, link_lines


def _find_matching_section_index(
    sections: list[_ManagedSection],
    heading: str,
    section_key: str | None,
) -> int | None:
    """严格按顺序定位目标小节：1. section_key 相等 -> 2. 标题逐字相等 -> 3. 标题二元组 Jaccard >= 0.62。"""
    clean_heading = heading.strip()
    clean_key = _normalize_section_key(section_key)

    if clean_key:
        for idx, sec in enumerate(sections):
            if sec.section_key and sec.section_key == clean_key:
                return idx

    for idx, sec in enumerate(sections):
        if sec.heading.strip() == clean_heading:
            return idx

    best_idx: int | None = None
    best_sim = 0.0
    for idx, sec in enumerate(sections):
        sim = _title_jaccard(sec.heading, clean_heading)
        if sim >= SECTION_SIMILARITY_THRESHOLD and sim > best_sim:
            best_sim = sim
            best_idx = idx
    return best_idx


def _decorate_inferred_body(body: str, fact_kind: str) -> str:
    clean = body.strip()
    if fact_kind == "inferred":
        if clean and not clean.startswith("[印象/待印证]"):
            return f"{_INFERRED_SECTION_PREFIX}{clean}"
        return clean
    if clean.startswith(_INFERRED_SECTION_PREFIX):
        return clean[len(_INFERRED_SECTION_PREFIX) :].lstrip()
    if clean.startswith("[印象/待印证]"):
        return clean[len("[印象/待印证]") :].lstrip()
    return clean


def _upsert_managed_section(
    sections: list[_ManagedSection],
    heading: str,
    body: str,
    *,
    section_key: str | None = None,
    today_str: str = "",
    record_deprecated: bool = True,
    fact_kind: str = "observed",
) -> list[_ManagedSection]:
    """按三层规则匹配小节并就地替换；默认在旧正文变化时追加「> 已废止」行（STATE 槽位不追加）。"""
    clean_heading = heading.strip()
    eff_fk = fact_kind if fact_kind in VALID_FACT_KINDS else "observed"
    clean_body = _decorate_inferred_body(body, eff_fk)
    clean_key = _normalize_section_key(section_key)
    eff_today = today_str or dt.date.today().isoformat()
    stored_fk = "inferred" if eff_fk == "inferred" else None

    match_idx = _find_matching_section_index(sections, clean_heading, clean_key)
    updated = list(sections)
    if match_idx is None:
        updated.append(
            _ManagedSection(
                heading=clean_heading,
                body=clean_body,
                section_key=clean_key,
                fact_kind=stored_fk,
            )
        )
        return updated

    old_sec = sections[match_idx]
    if not record_deprecated:
        merged_body = clean_body
    else:
        old_active, deprecated_lines = _split_section_body_and_deprecated(old_sec.body)
        norm_old = " ".join(old_active.split())
        norm_new = " ".join(clean_body.split())
        if norm_old and norm_old != norm_new:
            snippet = norm_old[:MAX_DEPRECATED_SNIPPET_CHARS]
            deprecated_lines.append(f"{_DEPRECATED_LINE_PREFIX}{eff_today}）：{snippet}")
        deprecated_lines = deprecated_lines[-MAX_DEPRECATED_LINES:]

        if deprecated_lines:
            merged_body = f"{clean_body}\n\n" + "\n".join(deprecated_lines)
        else:
            merged_body = clean_body

    resolved_key = clean_key if clean_key else old_sec.section_key
    updated[match_idx] = _ManagedSection(
        heading=clean_heading,
        body=merged_body,
        section_key=resolved_key,
        fact_kind=stored_fk,
    )
    return updated


def _clean_link_title(raw: str) -> str:
    s = str(raw or "").strip().strip("[]").strip()
    if s.lower().endswith(".md"):
        s = s[:-3].strip()
    return s


def _collect_candidate_links(
    config: AppConfig,
    *,
    op_links: list[str],
    title: str,
    content: str,
    self_rel: str,
    self_stem: str,
    extra_excludes: set[str] | None = None,
) -> tuple[list[str], set[str]]:
    """汇总 op 显式 links 与检索自动命中的候选标题（排除自身）。"""
    excludes = {x for x in (title.strip(), self_stem.strip()) if x}
    if extra_excludes:
        excludes.update(x.strip() for x in extra_excludes if x and x.strip())

    candidates: list[str] = []
    for lk in op_links:
        clean = _clean_link_title(lk)
        if clean and clean not in excludes and clean not in candidates:
            candidates.append(clean)

    query = f"{title} {content[:60]}".strip()
    if query:
        try:
            res = search_notes(config, query, k_override=2)
            for hit in res.get("hits") or []:
                hit_path = str(hit.get("path") or "").replace("\\", "/")
                hit_title = _clean_link_title(str(hit.get("title") or ""))
                if not hit_title:
                    continue
                if hit_path == self_rel or Path(hit_path).stem == self_stem:
                    continue
                if hit_title in excludes or hit_title in candidates:
                    continue
                candidates.append(hit_title)
        except Exception:
            pass

    return candidates, excludes


def _merge_link_lines(
    existing_link_lines: list[str],
    candidate_links: list[str],
    *,
    exclude_names: set[str],
) -> list[str]:
    """保留所有已有链接行（含手写），仅补充不重复的 - related_to [[标题]]。"""
    out = list(existing_link_lines)
    seen_targets: set[str] = set()
    for line in existing_link_lines:
        for m in _WIKILINK_RE.finditer(line):
            target = m.group(1).strip()
            if target:
                seen_targets.add(target)

    for raw in candidate_links:
        clean = _clean_link_title(raw)
        if not clean or clean in exclude_names or clean in seen_targets:
            continue
        out.append(f"- related_to [[{clean}]]")
        seen_targets.add(clean)
    return out


def _render_managed_sections(
    preamble: str,
    sections: list[_ManagedSection],
    link_lines: list[str],
    source_lines: list[str] | None = None,
) -> str:
    parts: list[str] = []
    if preamble.strip():
        parts.append(preamble.strip())
    for sec in sections:
        header = f"### {sec.heading}"
        if sec.section_key:
            header = f"{header}\n<!-- section_key: {sec.section_key} -->"
        if sec.fact_kind == "inferred":
            header = f"{header}\n<!-- fact_kind: inferred -->"
        body_clean = sec.body.strip()
        parts.append(f"{header}\n\n{body_clean}" if body_clean else header)
    # 解析时「来源」行会随「关联」一起回来，这里按前缀把它们分回各自的小节
    derived_source = [ln for ln in link_lines if "来源：" in ln]
    derived_links = [ln for ln in link_lines if "来源：" not in ln]
    all_sources = list(source_lines or [])
    seen_sources: set[str] = set()
    for ln in all_sources:
        m_sid = _SESSION_ID_RE.search(ln)
        seen_sources.add(m_sid.group(0).lower() if m_sid else ln.strip())
    for ln in derived_source:
        m_sid = _SESSION_ID_RE.search(ln)
        key = m_sid.group(0).lower() if m_sid else ln.strip()
        if key in seen_sources:
            continue
        all_sources.append(ln)
        seen_sources.add(key)
    if derived_links:
        parts.append("## 关联\n" + "\n".join(derived_links))
    if all_sources:
        parts.append("## 来源\n" + "\n".join(all_sources))
    return "\n\n".join(parts).strip()


_SESSION_ID_RE = re.compile(r"local-([0-9a-f]{16,})", re.IGNORECASE)


def _extract_session_sources(source_refs: Any) -> list[tuple[str, str]]:
    """从 source_refs 中提取去重的 (client, 完整 session_id) 列表。

    例如 `hermes:local-<64hex>:turn:19` -> `("hermes", "local-<64hex>")`。
    """
    found: list[tuple[str, str]] = []
    seen_sids: set[str] = set()
    refs = source_refs if isinstance(source_refs, list) else []
    for ref in refs:
        raw = str(ref or "").strip()
        m = _SESSION_ID_RE.search(raw)
        if not m:
            continue
        sid = f"local-{m.group(1).lower()}"
        if sid in seen_sids:
            continue
        seen_sids.add(sid)
        client = "hermes"
        if ":" in raw:
            prefix = raw.split(":", 1)[0].strip()
            if prefix and not prefix.lower().startswith("local-"):
                client = display_client_id(prefix) or "hermes"
        found.append((client, sid))
    return found


def _format_source_lines(
    session_sources: list[tuple[str, str]] | None,
    existing: list[str] | None = None,
) -> list[str]:
    """合并「来源」小节的纯文本行（不建 wikilink），按完整 session_id 去重。"""
    out = list(existing or [])
    seen_sids: set[str] = set()
    seen_lines: set[str] = set()
    for line in out:
        seen_lines.add(line.strip())
        m = _SESSION_ID_RE.search(line)
        if m:
            seen_sids.add(m.group(0).lower())
    for client, sid in session_sources or []:
        norm_sid = sid.lower()
        line = f"- 来源：{client} 会话 {norm_sid}"
        if norm_sid in seen_sids or line in seen_lines:
            continue
        out.append(line)
        seen_sids.add(norm_sid)
        seen_lines.add(line)
    return out


def _format_longterm_note_content(
    *,
    existing_text: str | None,
    note_type: str,
    title: str,
    content: str,
    keys: list[str],
    tags: list[str],
    fact_key: str | None,
    evidence_level: str,
    source_refs: list[str],
    trusted_source: str,
    trusted_domain: str,
    today_str: str,
    candidate_links: list[str] | None = None,
    exclude_link_names: set[str] | None = None,
    session_sources: list[tuple[str, str]] | None = None,
    as_section: bool = False,
    section_key: str | None = None,
    summary: str | None = None,
    record_deprecated: bool | None = None,
    fact_kind: str = "observed",
) -> str:
    """生成或更新长期笔记：新建写正文+关联，已有文件在受管块内追加/替换 ### 小节并合并 frontmatter。"""
    excl = set(exclude_link_names or ())
    excl.add(title.strip())
    links_in = list(candidate_links or [])
    clean_section_key = _normalize_section_key(section_key)
    clean_summary = _normalize_summary(summary)
    eff_fk = fact_kind if fact_kind in VALID_FACT_KINDS else "observed"

    if existing_text is None:
        decorated_content = _decorate_inferred_body(content, eff_fk)
        fm: dict[str, Any] = {
            "type": note_type,
            "title": title,
            "summary": _decorate_inferred_body(clean_summary or _derive_note_summary(content), eff_fk),
            "proactive_owned": True,
            "created": today_str,
            "updated": today_str,
            "source": trusted_source,
            "domain": trusted_domain,
            "status": "active",
            "evidence_level": evidence_level,
        }
        if eff_fk == "inferred":
            fm["fact_kind"] = "inferred"
        if fact_key:
            fm["fact_key"] = fact_key
        if keys:
            fm["keys"] = _merge_str_list_ordered([], keys)
        if tags:
            fm["tags"] = _merge_str_list_ordered([], tags)
        if source_refs:
            fm["source_refs"] = _merge_str_list_ordered([], source_refs, limit=MAX_SOURCE_REFS)
        link_lines = _merge_link_lines([], links_in, exclude_names=excl)
        source_lines = _format_source_lines(session_sources)
        if as_section or clean_section_key:
            managed_body = _render_managed_sections(
                "",
                [
                    _ManagedSection(
                        heading=title,
                        body=decorated_content,
                        section_key=clean_section_key,
                        fact_kind="inferred" if eff_fk == "inferred" else None,
                    )
                ],
                link_lines,
                source_lines,
            )
        else:
            managed_body = _render_managed_sections(decorated_content, [], link_lines, source_lines)
        header = f"{_dump_frontmatter(fm)}\n# {title}\n\n"
        return _merge_managed_block(None, default_header=header, managed_body=managed_body)

    fm, body = _parse_frontmatter_and_body(existing_text)
    if not fm.get("type"):
        fm["type"] = note_type
    if not fm.get("title"):
        fm["title"] = title
    # 多小节笔记（大类事实页 / 项目页）的 summary 是「这一页是干什么的」，不能被某一个小节
    # 的摘要顶掉——实测每写一节就把页摘要换成那一节的内容，MEMORY_INDEX 里整页描述就丢了。
    # 单小节或零小节的笔记才允许随内容刷新。
    existing_section_count = len(re.findall(r"<!--\s*section_key:", existing_text))
    if existing_section_count == 0 and fm.get("fact_kind") == "inferred" and eff_fk == "observed":
        fm.pop("fact_kind", None)
    if clean_summary and (existing_section_count <= 1 or not str(fm.get("summary") or "").strip()):
        fm["summary"] = clean_summary
    elif not str(fm.get("summary") or "").strip():
        fm["summary"] = _derive_note_summary(content)
    if not fm.get("created"):
        fm["created"] = today_str
    fm["updated"] = today_str
    if not fm.get("source"):
        fm["source"] = trusted_source
    if not fm.get("domain"):
        fm["domain"] = trusted_domain
    if not fm.get("status"):
        fm["status"] = "active"
    fm["evidence_level"] = _higher_evidence_level(fm.get("evidence_level"), evidence_level)
    if fact_key:
        fm["fact_key"] = fact_key
    merged_keys = _merge_str_list_ordered(fm.get("keys"), keys)
    if merged_keys:
        fm["keys"] = merged_keys
    merged_tags = _merge_str_list_ordered(fm.get("tags"), tags)
    if merged_tags:
        fm["tags"] = merged_tags
    merged_refs = _merge_str_list_ordered(fm.get("source_refs"), source_refs, limit=MAX_SOURCE_REFS)
    if merged_refs:
        fm["source_refs"] = merged_refs

    existing_managed = _extract_managed_block(body)
    preamble, sections, existing_links = _parse_managed_sections(existing_managed)
    eff_record_deprecated = (
        record_deprecated
        if record_deprecated is not None
        else (str(note_type or "").strip().lower() != "state")
    )
    sections = _upsert_managed_section(
        sections,
        title,
        content,
        section_key=clean_section_key,
        today_str=today_str,
        record_deprecated=eff_record_deprecated,
        fact_kind=eff_fk,
    )
    link_lines = _merge_link_lines(existing_links, links_in, exclude_names=excl)
    source_lines = _format_source_lines(session_sources)
    managed_body = _render_managed_sections(preamble, sections, link_lines, source_lines)

    merged_body = _merge_managed_block(
        body.lstrip("\r\n"),
        default_header=f"# {fm.get('title') or title}\n\n",
        managed_body=managed_body,
    )
    return f"{_dump_frontmatter(fm)}\n{merged_body}"


def _format_project_managed_body(managed_content: str, evidence_level: str) -> str:
    """由服务端生成结构化 evidence_level 头，防止 managed_content 绕过校验伪造 verified。"""
    cleaned_lines = [
        ln for ln in managed_content.splitlines() if not _PROJECT_EV_LINE_RE.match(ln)
    ]
    body = "\n".join(cleaned_lines).strip()
    if evidence_level != "verified":
        body = re.sub(r"(?im)\bstatus\s*:\s*verified\b", "status: reported", body)
    return f"evidence_level: {evidence_level}\n{body}".strip()


def _regenerate_project_overview(config: AppConfig) -> Path | None:
    """仅更新 _Overview.md 的受管块，完整保留其手工段落与前后文本，并校验路径/符号链接。"""
    overview_rel = "20_LongTerm/Projects/_Overview.md"
    overview_path = _assert_safe_profile_subpath(config, overview_rel)
    projects_dir = overview_path.parent
    if not projects_dir.exists():
        return None
    if projects_dir.is_symlink():
        raise BatchValidationError("禁止通过符号链接 Projects 目录生成 _Overview.md")

    entries: list[tuple[str, str]] = []
    for md_file in sorted(projects_dir.glob("*.md")):
        if md_file.name == "_Overview.md" or md_file.is_symlink():
            continue
        text = md_file.read_text(encoding="utf-8", errors="replace")
        managed = _extract_managed_block(text)
        if not managed:
            continue
        # 只取一句话概要：跳过 evidence_level 行、标题行、HTML 注释行与已废止行，取第一段实质内容的首句。
        summary = ""
        for raw_line in managed.splitlines():
            line = raw_line.strip()
            if (
                not line
                or line.startswith("#")
                or line.startswith("evidence_level:")
                or line.startswith("<!--")
                or line.startswith(_DEPRECATED_LINE_PREFIX)
                or line.startswith("> 已废止")
            ):
                continue
            if line.startswith("##") or line.startswith("- "):
                line = line.lstrip("- ").strip()
            summary = line
            break
        for sep in ("。", "；", "！", "？"):
            idx = summary.find(sep)
            if 0 < idx:
                summary = summary[: idx + 1]
                break
        summary = summary[:120].strip()
        entries.append((md_file.stem, summary))

    if not entries:
        return None

    managed_lines: list[str] = []
    for name, summary in entries:
        managed_lines.append(f"## [[{name}]]")
        managed_lines.append("")
        managed_lines.append(summary or "（暂无摘要）")
        managed_lines.append("")
    managed_body = "\n".join(managed_lines).strip()

    existing_text = overview_path.read_text(encoding="utf-8") if overview_path.exists() else None
    default_header = (
        "---\n"
        "type: moc\n"
        'title: "Projects Overview"\n'
        "generated_by: proactive_stage2\n"
        "---\n\n"
        "# Projects Overview\n\n"
    )
    merged = _merge_managed_block(
        existing_text,
        default_header=default_header,
        managed_body=managed_body,
    )
    atomic_write_text(overview_path, merged)
    return overview_path


def _resolve_diary_author(
    job: ClaimedJob,
    matched_events: list[StoredEvent],
) -> str:
    """推断日记署名：job.client 非空时直接规范化；夜间任务 job.client 为空时按事件出现最多的真实客户端归类。"""
    if str(job.client or "").strip():
        return normalize_diary_author(str(job.client))
    if not matched_events:
        return normalize_diary_author("")
    counts: dict[str, int] = {}
    order: list[str] = []
    for ev in matched_events:
        author = normalize_diary_author(str(getattr(ev, "client", "") or ""))
        if author not in counts:
            counts[author] = 0
            order.append(author)
        counts[author] += 1
    return max(order, key=lambda name: counts[name])


def _resolve_box_date(op: dict[str, Any], clock: Any) -> str:
    """BOX 条目日期：优先用显式 event_date（YYYY-MM-DD），否则取本地今天。"""
    raw = str(op.get("event_date") or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return clock.to_local(clock.now_utc()).strftime("%Y-%m-%d")


def _resolve_diary_datetime(
    op: dict[str, Any],
    job: ClaimedJob,
    matched_events: list[StoredEvent],
    clock: Clock,
    *,
    config: AppConfig | None = None,
) -> dt.datetime:
    """日记日期严格限定在源事件本地日期或夜间窗口日期范围内，绝不接受模型任意日期。

    时间戳别写死 22:00：夜间任务实际在 22:30 落盘，写死会让日记时间和事实打架。
    当天就记真实落盘时间；补写往日才回落到夜间调度时刻（取配置里的 hour/minute）。
    """
    nightly_h, nightly_m = 22, 30
    if config is not None:
        proactive = config.memory.proactive
        nightly_h = int(getattr(proactive, "nightly_hour", nightly_h) or nightly_h)
        nightly_m = int(getattr(proactive, "nightly_minute", nightly_m) or 0)
    now_local = clock.to_local(clock.now_utc()).replace(tzinfo=None)
    allowed_dates: set[str] = set()
    for ev in matched_events:
        utc_dt = ensure_utc(dt.datetime.fromisoformat(ev.occurred_at_utc))
        allowed_dates.add(clock.to_local(utc_dt).strftime("%Y-%m-%d"))
    if job.job_type in ("nightly", "nightly_diary") and job.window_id:
        allowed_dates.add(job.window_id)

    raw_date = str(op.get("event_date") or "").strip()
    if raw_date:
        try:
            parsed_d = dt.date.fromisoformat(raw_date)
        except ValueError as exc:
            raise BatchValidationError(f"diary_append 非法 event_date: {raw_date!r}") from exc
        if allowed_dates and parsed_d.isoformat() not in allowed_dates:
            raise BatchValidationError(
                f"diary_append event_date {raw_date!r} 超出源事件/窗口日期范围 {sorted(allowed_dates)}"
            )
        return (
            now_local
            if parsed_d == now_local.date()
            else dt.datetime(parsed_d.year, parsed_d.month, parsed_d.day, nightly_h, nightly_m, 0)
        )

    if matched_events:
        utc_dt = ensure_utc(dt.datetime.fromisoformat(matched_events[0].occurred_at_utc))
        return clock.to_local(utc_dt).replace(tzinfo=None)

    if job.window_id:
        win_date = dt.date.fromisoformat(job.window_id)
        return (
            now_local
            if win_date == now_local.date()
            else dt.datetime(win_date.year, win_date.month, win_date.day, nightly_h, nightly_m, 0)
        )

    return clock.to_local(clock.now_utc()).replace(tzinfo=None)


def _diary_entry_body(content: str, *, kind: str = "daily") -> str:
    clean = " ".join(strip_wander_prefix(content).split())
    if kind == "wander" and clean:
        return f"[wander] {clean}"
    return clean


def _diary_contains_exact_entry(
    config: AppConfig,
    ledger: str,
    date_str: str,
    content: str,
    *,
    kind: str = "daily",
) -> bool:
    """精确行正文比对（绝不使用子串匹配），用于崩溃恢复幂等。"""
    target = diary_day_file(config, ledger, date_str)
    if not target.exists():
        return False
    norm_new = _diary_entry_body(content, kind=kind)
    if not norm_new:
        return False
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _DIARY_LINE_RE.match(line.strip())
        if not m:
            continue
        if " ".join(m.group(1).split()) == norm_new:
            return True
    return False


def _replace_diary_auto_entry(
    target: Path,
    old_content: str,
    new_content: str,
    *,
    now_dt: dt.datetime,
    old_kind: str = "daily",
    new_kind: str = "daily",
    author: str = "",
    occurred_hint: str = "",
) -> bool:
    """在日记文件中就地更新同一证据来源的自动条目（精确匹配旧正文，绝不误改其他条目）。"""
    if not target.exists():
        return False
    norm_old = _diary_entry_body(old_content, kind=old_kind)
    clean_new = strip_wander_prefix(new_content)
    if not clean_new:
        return False
    clean_author = normalize_diary_author(author)
    clean_occ = " ".join(str(occurred_hint or "").replace(")", "").replace("(", "").split()).strip()
    occ_tag = f" (事发: {clean_occ})" if clean_occ else ""
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    for idx, line in enumerate(lines):
        m = _DIARY_LINE_RE.match(line.strip())
        if m and " ".join(m.group(1).split()) == norm_old:
            time_str = now_dt.strftime("%H:%M:%S")
            kind_tag = " [wander]" if new_kind == "wander" else ""
            lines[idx] = f"- [{time_str}]{occ_tag} ({clean_author}){kind_tag} {clean_new}\n"
            atomic_write_text(target, "".join(lines))
            return True
    return False


def _existing_diary_timestamps(target: Path) -> set[str]:
    """读取目标日记文件中已出现的 HH:MM:SS 时间戳集合，用于避免多条写入时间戳撞车。"""
    if not target.exists():
        return set()
    used: set[str] = set()
    ts_re = re.compile(r"^-\s*\[(\d{2}:\d{2}:\d{2})\]")
    try:
        for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
            m = ts_re.match(line.strip())
            if m:
                used.add(m.group(1))
    except OSError:
        pass
    return used


def _allocate_unique_diary_dt(base_dt: dt.datetime, used_times: set[str]) -> dt.datetime:
    """确保同日同一账本内多条日记的时间戳不重复（撞车则顺延 1 秒，不跨天）。"""
    cur = base_dt
    day_end = base_dt.replace(hour=23, minute=59, second=59)
    while cur.strftime("%H:%M:%S") in used_times and cur < day_end:
        cur = cur + dt.timedelta(seconds=1)
    used_times.add(cur.strftime("%H:%M:%S"))
    return cur


def _derive_op_id(job: ClaimedJob, segment_index: int, op_type: str, dedupe_key: str) -> str:
    digest = sha256_text(f"{op_type}:{dedupe_key}")[:16]
    return f"{job.idempotency_key}:{int(segment_index)}:{digest}"


def _derive_dedupe_key(op: dict[str, Any]) -> str:
    op_type = str(op["op_type"])
    if op_type == "diary_append":
        ledger = str(op.get("ledger") or "").strip().lower()
        kind = str(op.get("kind") or "daily").strip().lower()
        date_hint = str(op.get("_resolved_date") or "")
        canonical_refs = op.get("_canonical_source_refs") or []
        refs_digest = sha256_text("|".join(canonical_refs))[:24]
        base_key = f"diary:{ledger}:{date_hint}:refs:{refs_digest}"
        if kind != "daily":
            base_key = f"{base_key}:kind:{kind}"
        slot = int(op.get("_diary_slot") or 0)
        if slot > 0:
            return f"{base_key}:slot:{slot}"
        return base_key
    if op_type == "longterm_upsert":
        fact_key = str(op.get("fact_key") or "").strip()
        slot = fact_key or str(op.get("_dedupe_slot") or op.get("_resolved_rel") or "")
        content_hash = sha256_text(" ".join(str(op.get("content") or "").split()))[:16]
        extra = []
        sec_key = _normalize_section_key(op.get("section_key"))
        if sec_key:
            extra.append(f"sk:{sec_key}")
        summary_val = _normalize_summary(op.get("summary"))
        if summary_val:
            extra.append(f"sm:{sha256_text(summary_val)[:8]}")
        suffix = (":" + ":".join(extra)) if extra else ""
        return f"slot:{slot}:{content_hash}{suffix}"
    if op_type == "project_update":
        project = _sanitize_filename(str(op.get("project") or op.get("title") or ""))
        block_hash = sha256_text(str(op.get("managed_content") or "").strip())[:16]
        summary_val = _normalize_summary(op.get("summary"))
        suffix = f":sm:{sha256_text(summary_val)[:8]}" if summary_val else ""
        return f"project:{project}:{block_hash}{suffix}"
    if op_type == "box_send":
        body = sha256_text(" ".join(str(op.get("content") or "").split()))[:16]
        return f"box:send:{op.get('_resolved_date') or ''}:{body}"
    if op_type == "box_receive":
        idx = ",".join(str(int(i)) for i in (op.get("indexes") or []) if str(i).strip().isdigit())
        return f"box:recv:{op.get('_resolved_date') or ''}:{idx}"
    if op_type == "hot_update":
        return f"hot:{sha256_text(str(op.get('content') or '').strip())[:16]}"
    if op_type == "handoff_upsert":
        tk = str(op.get("task_key") or "").strip()
        st = str(op.get("status") or "").strip().lower()
        sm = sha256_text(str(op.get("summary") or "").strip())[:16]
        return f"handoff:{tk}:{st}:{sm}"
    if op_type in COGNITION_OP_TYPES:
        core = {k: v for k, v in op.items() if not str(k).startswith("_")}
        return f"cog:{op_type}:{sha256_text(json.dumps(core, sort_keys=True, ensure_ascii=False))[:20]}"
    return sha256_text(json.dumps(op, sort_keys=True, ensure_ascii=False))[:24]


_SELF_ACTION_SUFFIX = (
    r"(?:可回|能说|主动开口|写日记|沉默|连出|自己说|自己想|的状态|的小屋|的房间|的记忆|的日记|的念头|的日常|的灵魂)"
)
_SELF_OBJECT_PREFIX = r"(?:把|让|控制|锁住|关掉|唤醒|提醒)"
_SELF_OBJECT_SUFFIX = r"(?:自己|开口|说话|沉默|锁在|写|读|发|停)"


def _compile_third_person_self_patterns(
    forbidden_pronouns: tuple[str, ...],
    agent_name: str = "",
) -> list[re.Pattern[str]]:
    patterns: list[re.Pattern[str]] = []
    clean_name = str(agent_name or "").strip()
    has_custom_name = bool(clean_name and clean_name.lower() != "assistant")
    for raw_p in forbidden_pronouns:
        pron = str(raw_p or "").strip()
        if not pron:
            continue
        esc_p = re.escape(pron)
        if has_custom_name:
            esc_n = re.escape(clean_name)
            patterns.append(re.compile(rf"(?i){esc_n}[^。！？\n]{{0,20}}{esc_p}"))
            patterns.append(re.compile(rf"(?i){esc_p}[^。！？\n]{{0,12}}{esc_n}"))
        patterns.append(re.compile(rf"{esc_p}{_SELF_ACTION_SUFFIX}"))
        patterns.append(re.compile(rf"{_SELF_OBJECT_PREFIX}{esc_p}{_SELF_OBJECT_SUFFIX}"))
    return patterns


def _find_third_person_self_reference(
    text: str,
    *,
    config: AppConfig | None = None,
) -> str | None:
    """检测文本中明显把当前人格主体写成禁用第三人称代词的高置信度片段（不误杀第三方人物）。"""
    if not text:
        return None
    if config is not None:
        p_info = resolve_impulse_persona(config)
        if not p_info["enabled"]:
            return None
        forbidden = tuple(p_info["forbidden_self_pronouns"])
        agent_name = str(p_info["agent_name"] or "")
    else:
        forbidden = ("她",)
        agent_name = ""

    if not forbidden or not any(p in text for p in forbidden):
        return None

    for pat in _compile_third_person_self_patterns(forbidden, agent_name=agent_name):
        m = pat.search(text)
        if m:
            return m.group(0)
    return None


def _assert_first_person_perspective(
    idx: int,
    op_type: str,
    text: str,
    *,
    config: AppConfig | None = None,
) -> None:
    hit = _find_third_person_self_reference(text, config=config)
    if hit:
        p_info = resolve_impulse_persona(config)
        pron_label = "/".join(p_info["forbidden_self_pronouns"]) or "她"
        self_pron = p_info["self_pronoun"] or "我"
        agent_name = p_info["agent_name"] or "自身"
        raise BatchValidationError(
            f"operation[{idx}] {op_type} 禁止用第三人称「{pron_label}」指代 {agent_name} 本人"
            f"（命中 {hit!r}），请改用第一人称「{self_pron}」"
        )


def _is_proactive_owned_note(path: Path) -> bool:
    """判断目标是否为主动复盘生成的受管笔记（而非用户手写笔记）。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:2000]
    except OSError:
        return False
    if not text.startswith("---"):
        return False
    parts = text.split("---", 2)
    head = parts[1] if len(parts) >= 2 else ""
    if "proactive_owned: true" in head:
        return True
    # 旧版本生成的长期笔记：frontmatter 同时带 evidence_level 与 source_refs。
    return "evidence_level:" in head and "source_refs:" in head


def _check_hash_conflict(
    *,
    rel: str,
    target: Path,
    expected_hash: str,
    snapshot_hashes: dict[str, str] | None,
    initial_snapshot_hashes: dict[str, str] | None = None,
    trusted_post_write_hashes: dict[str, str] | None = None,
) -> str | None:
    """校验新旧目标文件的预期哈希（缺失目标带 expected_hash 视为创建冲突，已有目标必须有匹配哈希）。"""
    snap_hash = (snapshot_hashes or {}).get(rel, "")
    trusted_hash = (trusted_post_write_hashes or {}).get(rel, "")
    initial_hash = (initial_snapshot_hashes or {}).get(rel, "")
    if not target.exists():
        if expected_hash:
            raise ConflictError(f"创建冲突：目标 {rel} 不存在但提供了 expected_hash={expected_hash[:12]}")
        if snap_hash or trusted_hash:
            raise ConflictError(f"冲突：读取快照中存在 {rel}，但当前文件已消失")
        return None

    if trusted_hash and expected_hash and initial_hash and expected_hash == initial_hash:
        # 同一任务前序分段已写入该目标，后续分段若沿用任务初快照哈希，改用可信写后哈希校验外部并发修改
        req_hash = trusted_hash
    else:
        req_hash = expected_hash or trusted_hash or snap_hash
    if not req_hash:
        # 系统自己生成的笔记（frontmatter 带 evidence_level/source_refs）跨任务续写时，
        # 模型这一批的上下文里未必包含该文件（快照只收预算内的相关笔记），因此拿不到哈希。
        # 只要目标确实是本系统生成的受管笔记、且用户没有手工改写其受管块之外的内容，
        # 允许按受管块合并更新；人工笔记仍然必须提供哈希，不能靠这条放松覆盖手写内容。
        if _is_proactive_owned_note(target):
            return None
        raise ConflictError(f"更新已有文件 {rel} 必须提供 expected_hash 或服务端读取快照哈希")
    cur_hash = sha256_text(target.read_text(encoding="utf-8"))
    if cur_hash != req_hash:
        raise ConflictError(f"冲突拒绝覆盖 {rel}: expected={req_hash[:12]} actual={cur_hash[:12]}")
    return req_hash


def validate_and_apply_batch(
    config: AppConfig,
    store: ProactiveStore,
    job: ClaimedJob,
    events: list[StoredEvent],
    raw_output: dict[str, Any],
    *,
    segment_index: int = 0,
    write_lock: threading.Lock | None = None,
    clock: Clock | None = None,
    dry_run: bool = False,
    snapshot_hashes: dict[str, str] | None = None,
    initial_snapshot_hashes: dict[str, str] | None = None,
    trusted_post_write_hashes: dict[str, str] | None = None,
    lease_check: Callable[[], bool] | None = None,
) -> ApplySummary:
    """先整批校验，再在 broker 写锁下复检哈希与租约并幂等执行投影与重索引。"""
    if not isinstance(raw_output, dict):
        raise BatchValidationError("模型输出必须为 JSON 对象")
    outcome = str(raw_output.get("outcome") or "").strip()
    if outcome not in ("no_change", "operations"):
        raise BatchValidationError(f"非法 outcome: {outcome!r}")
    ops = raw_output.get("operations")
    extra_cog_ops = raw_output.get("cognition_ops")
    if outcome == "no_change":
        if ops not in (None, []) or extra_cog_ops not in (None, []):
            raise BatchValidationError("outcome=no_change 时 operations 必须为空")
        return ApplySummary(
            outcome="no_change",
            applied_count=0,
            skipped_dedupe_count=0,
            reindexed=False,
            operations=[],
        )

    if ops is None and isinstance(extra_cog_ops, list):
        ops = []
    if not isinstance(ops, list):
        raise BatchValidationError("operations 必须为列表")
    if extra_cog_ops is not None:
        if not isinstance(extra_cog_ops, list):
            raise BatchValidationError("cognition_ops 必须为列表")
        ops = [*ops, *extra_cog_ops]
    if len(ops) > MAX_BATCH_OPS:
        raise BatchValidationError(f"operations 数量超限 ({len(ops)} > {MAX_BATCH_OPS})")
    if len(ops) == 0:
        return ApplySummary(
            outcome="no_change",
            applied_count=0,
            skipped_dedupe_count=0,
            reindexed=False,
            operations=[],
        )

    eff_clock = clock or SystemClock()
    today_str = eff_clock.to_local(eff_clock.now_utc()).strftime("%Y-%m-%d")
    p_info = resolve_impulse_persona(config)
    persona_agent_lower = str(p_info.get("agent_name") or "").strip().lower()
    mem_persona = getattr(config.memory, "persona", None)
    cognition_filename = str(getattr(mem_persona, "cognition_file", "COGNITION.md") or "COGNITION.md").strip() or "COGNITION.md"
    validated_ops: list[dict[str, Any]] = []
    pre_lock_checks: list[tuple[Path, str, str | None]] = []
    diary_slot_counts: dict[tuple[str, str, str, str], int] = {}

    # 第一阶段：整批严格校验（任意一条不合规即中止，零写入）
    for idx, raw_op in enumerate(ops):
        if not isinstance(raw_op, dict):
            raise BatchValidationError(f"operation[{idx}] 必须为对象")
        if raw_op.get("delete") is True or raw_op.get("action") == "delete":
            raise BatchValidationError(f"operation[{idx}] 禁止删除操作")
        op_type = str(raw_op.get("op_type") or "").strip()
        if op_type not in ALLOWED_OP_TYPES:
            raise BatchValidationError(f"operation[{idx}] 不支持的 op_type: {op_type!r}")

        op = dict(raw_op)
        diary_kind = "daily"
        if op_type == "diary_append":
            try:
                diary_kind = normalize_diary_kind(op.get("kind"))
            except ValueError as exc:
                raise BatchValidationError(f"operation[{idx}] {exc}") from exc
            op["kind"] = diary_kind

        # 防自我强化溯源硬防火墙：先解析 longterm_upsert 的 fact_kind，拦截以自身日记/状态/漫游冒充客观事实来源
        fact_kind = "observed"
        if op_type == "longterm_upsert":
            raw_fk = str(op.get("fact_kind") or "observed").strip().lower() or "observed"
            if raw_fk not in VALID_FACT_KINDS:
                raise BatchValidationError(
                    f"operation[{idx}] 非法 fact_kind: {op.get('fact_kind')!r}（仅支持 'observed' | 'inferred'）"
                )
            fact_kind = raw_fk
            op["fact_kind"] = fact_kind
            lt_note_type = str(op.get("note_type") or "").strip().lower()
            if lt_note_type in ("fact", "decision") and (fact_kind == "observed" or lt_note_type == "decision"):
                raw_check_refs = _normalize_str_list(op.get("source_refs"))
                if not raw_check_refs:
                    raise BatchValidationError(
                        f"operation[{idx}] observed {lt_note_type} 必须提供非空真人/工具事件 source_refs"
                    )
                for r_item in raw_check_refs:
                    r_low = r_item.lower()
                    if any(r_low.startswith(pref) for pref in _CIRCULAR_PROVENANCE_PREFIXES):
                        raise BatchValidationError(
                            f"operation[{idx}] observed {lt_note_type} 禁止引用自身日记/状态/漫游循环强化: {r_item!r}"
                        )

        if op_type in COGNITION_OP_TYPES:
            source_refs, valid_human_refs, matched_events = _resolve_optional_human_refs(
                op.get("source_refs"),
                events,
            )
            op["source_refs"] = source_refs
            op["_canonical_source_refs"] = valid_human_refs
            op["_valid_human_refs"] = valid_human_refs
            op["_matched_events"] = matched_events
        else:
            allow_empty_refs = (
                (
                    job.job_type in ("nightly", "nightly_diary")
                    and (
                        (op_type == "diary_append" and (not events or diary_kind == "wander"))
                        or (
                            op_type == "longterm_upsert"
                            and str(op.get("note_type") or "").strip().lower() == "state"
                            and not events
                        )
                    )
                )
                or (
                    op_type == "longterm_upsert"
                    and fact_kind == "inferred"
                    and str(op.get("note_type") or "").strip().lower() == "fact"
                )
            )
            if allow_empty_refs:
                raw_refs = [
                    r
                    for r in _normalize_str_list(op.get("source_refs"))
                    if not any(r.lower().startswith(pref) for pref in _CIRCULAR_PROVENANCE_PREFIXES)
                ]
                if raw_refs:
                    source_refs, canonical_refs, matched_events = _resolve_source_refs(
                        raw_refs,
                        events,
                        idx,
                        op_type,
                    )
                else:
                    source_refs, canonical_refs, matched_events = [], [], []
            else:
                source_refs, canonical_refs, matched_events = _resolve_source_refs(
                    op.get("source_refs"),
                    events,
                    idx,
                    op_type,
                )
            op["source_refs"] = source_refs
            op["_canonical_source_refs"] = canonical_refs
            op["_matched_events"] = matched_events

        if op_type == "longterm_upsert":
            lt_nt = str(op.get("note_type") or "").strip().lower()
            if lt_nt in ("fact", "decision") and (fact_kind == "observed" or lt_nt == "decision"):
                if not matched_events or all(_is_autonomous_self_event(ev) for ev in matched_events):
                    raise BatchValidationError(
                        f"operation[{idx}] observed {lt_nt} 必须关联至少一条真实用户输入或外部工具事件（禁止仅引用自主开口）"
                    )

        if "target_path" in op and op["target_path"]:
            _assert_safe_profile_subpath(config, str(op["target_path"]))

        if op_type == "longterm_upsert":
            note_type = str(op.get("note_type") or "").strip().lower()
            if note_type not in _LONGTERM_DIRS:
                raise BatchValidationError(f"operation[{idx}] 非法 note_type: {note_type!r}")
            title = str(op.get("title") or "").strip()
            content = str(op.get("content") or "").strip()
            if not title or not content:
                raise BatchValidationError(f"operation[{idx}] longterm_upsert 缺少 title 或 content")
            if len(content) > MAX_LONGTERM_CHARS:
                raise BatchValidationError(
                    f"operation[{idx}] longterm_upsert 超出字符上限 ({len(content)} > {MAX_LONGTERM_CHARS})"
                )
            sec_key_raw = str(op.get("section_key") or "")
            self_title_keywords = ["自主开口", "自主行动", "人格", "状态"]
            if persona_agent_lower and persona_agent_lower != "assistant":
                self_title_keywords.append(persona_agent_lower)
            if (
                note_type == "state"
                or any(k in title.lower() for k in self_title_keywords)
                or sec_key_raw.startswith(("人格.", "自主行动.", "状态."))
                or (persona_agent_lower and sec_key_raw.lower().startswith(f"{persona_agent_lower}."))
            ):
                _assert_first_person_perspective(
                    idx,
                    "longterm_upsert",
                    f"{title}\n{content}",
                    config=config,
                )
            scope = str(op.get("scope") or "global").strip().lower()
            if scope not in ("global", "project"):
                raise BatchValidationError(f"operation[{idx}] 非法 scope: {scope!r}")
            op["scope"] = scope
            op["links"] = _normalize_str_list(op.get("links"))
            op["section_key"] = _normalize_section_key(op.get("section_key"))
            _assert_section_key_root(
                idx,
                op["section_key"],
                note_type=note_type,
                scope=scope,
                config=config,
            )
            op["summary"] = _normalize_summary(op.get("summary"))
            fact_key = str(op.get("fact_key") or "").strip() or None
            merge_into = str(op.get("merge_into") or "").strip() or None
            op["_merge_into"] = merge_into
            expected_hash = str(op.get("expected_hash") or "").strip()

            if scope == "global" and note_type == "project":
                # 模型有时把项目页标题直接写成 `PROJ-…`（旧命名习惯）。不纠正的话
                # 会绕开「按项目名复用」的逻辑，在 Projects 下另建一个同义文件。
                derived = re.sub(r"^PROJ-(\d+-)?", "", str(op.get("title") or ""), flags=re.IGNORECASE).strip()
                if derived:
                    op["project"] = derived
                    scope = "project"
                    op["scope"] = "project"

            if scope == "project":
                project_raw = str(op.get("project") or "").strip()
                if not project_raw:
                    raise BatchValidationError(
                        f"operation[{idx}] longterm_upsert scope=project 时必须提供 project"
                    )
                rel, proj_stem = _resolve_project_note_rel(config, project_raw)
                target = _assert_safe_profile_subpath(config, rel)
                op["_project_raw"] = project_raw
                op["_project_stem"] = proj_stem
                op["_needs_seq_alloc"] = False
                op["_resolved_rel"] = rel
                op["_resolved_target"] = target
                op["_dedupe_slot"] = f"{rel}#{title}"
                _preview_dk = _derive_dedupe_key(op)
                _preview_oid = str(op.get("op_id") or "").strip() or _derive_op_id(job, segment_index, op_type, _preview_dk)
                if not store.is_op_applied(_preview_oid):
                    req_hash = _check_hash_conflict(
                        rel=rel,
                        target=target,
                        expected_hash=expected_hash,
                        snapshot_hashes=snapshot_hashes,
                        initial_snapshot_hashes=initial_snapshot_hashes,
                        trusted_post_write_hashes=trusted_post_write_hashes,
                    )
                    pre_lock_checks.append((target, rel, req_hash))
            else:
                # 严格按顺序解析：1. fact_key -> 2. merge_into -> 3. 精确标题/stem -> 4. 新建
                # 槽位键与文件是否已存在解耦，保证同一 segment 重跑时 dedupe_key/op_id 稳定一致。
                stable_slot = (
                    f"{note_type}:{normalize_note_title(merge_into)}#{normalize_note_title(title)}"
                    if merge_into
                    else f"{note_type}:{normalize_note_title(title)}"
                )
                op["_dedupe_slot"] = stable_slot
                _preview_dk = _derive_dedupe_key(op)
                _preview_oid = str(op.get("op_id") or "").strip() or _derive_op_id(job, segment_index, op_type, _preview_dk)
                _already_applied = store.is_op_applied(_preview_oid)

                existing_rel = _find_existing_fact_key_path(config, fact_key) if fact_key else None
                if existing_rel is None:
                    existing_rel = _resolve_merge_route(
                        config, note_type, merge_into, op.get("section_key")
                    )
                if existing_rel is None:
                    existing_rel = _find_exact_title_target_path(config, note_type, title)

                if existing_rel is not None:
                    rel = existing_rel
                    target = _assert_safe_profile_subpath(config, rel)
                    if not _already_applied:
                        req_hash = _check_hash_conflict(
                            rel=rel,
                            target=target,
                            expected_hash=expected_hash,
                            snapshot_hashes=snapshot_hashes,
                            initial_snapshot_hashes=initial_snapshot_hashes,
                            trusted_post_write_hashes=trusted_post_write_hashes,
                        )
                        pre_lock_checks.append((target, rel, req_hash))
                    op["_needs_seq_alloc"] = False
                    op["_resolved_rel"] = rel
                    op["_resolved_target"] = target
                elif note_type == "entity":
                    # Entities 是受管白名单目录：entity 页只允许就地更新已有页面，
                    # 新建必须由用户明确要求后人工创建。实测夜间复盘会把工具链当 entity 建页。
                    raise BatchValidationError(
                        f"operation[{idx}] entity 页不允许新建（Entities 下只有既有白名单页面）；"
                        f"工具、方案、方法请用 fact 小节或 decision"
                    )
                elif note_type in _SEQ_PREFIX_BY_TYPE:
                    if expected_hash and not _already_applied:
                        raise ConflictError(
                            f"创建冲突：新建 {note_type} 笔记 {title!r} 不存在但提供了 expected_hash={expected_hash[:12]}"
                        )
                    preview_seq = _allocate_next_seq(config, note_type)
                    preview_rel = f"{_LONGTERM_DIRS[note_type]}/{_build_new_note_filename(note_type, title, seq=preview_seq)}"
                    _assert_safe_profile_subpath(config, preview_rel, check_naming=True)
                    op["_needs_seq_alloc"] = True
                    op["_resolved_rel"] = preview_rel
                    op["_resolved_target"] = config.profile_dir / preview_rel
                else:
                    date_ymd = _resolve_note_date_compact(op, job, eff_clock)
                    rel = f"{_LONGTERM_DIRS[note_type]}/{_build_new_note_filename(note_type, title, date_ymd)}"
                    target = _assert_safe_profile_subpath(config, rel, check_naming=True)
                    if not _already_applied:
                        req_hash = _check_hash_conflict(
                            rel=rel,
                            target=target,
                            expected_hash=expected_hash,
                            snapshot_hashes=snapshot_hashes,
                            initial_snapshot_hashes=initial_snapshot_hashes,
                            trusted_post_write_hashes=trusted_post_write_hashes,
                        )
                        pre_lock_checks.append((target, rel, req_hash))
                    op["_needs_seq_alloc"] = False
                    op["_resolved_rel"] = rel
                    op["_resolved_target"] = target

            op["evidence_level"] = _resolve_evidence_level(op.get("evidence_level"), matched_events, idx)
            trusted_source, trusted_domain = _trusted_source_and_domain(config, matched_events)
            op["_trusted_source"] = trusted_source
            op["_trusted_domain"] = trusted_domain

        elif op_type == "project_update":
            project = str(op.get("project") or op.get("title") or "").strip()
            raw_managed = str(op.get("managed_content") or op.get("content") or "").strip()
            if not project or not raw_managed:
                raise BatchValidationError(f"operation[{idx}] project_update 缺少 project 或 managed_content")
            if len(raw_managed) > MAX_PROJECT_MANAGED_CHARS:
                raise BatchValidationError(
                    f"operation[{idx}] project_update 超出字符上限 ({len(raw_managed)} > {MAX_PROJECT_MANAGED_CHARS})"
                )
            rel, slug = _resolve_project_note_rel(config, project)
            target = _assert_safe_profile_subpath(config, rel, check_naming=True)
            expected_hash = str(op.get("expected_hash") or "").strip()
            ev_level = _resolve_evidence_level(op.get("evidence_level"), matched_events, idx)
            op["project"] = slug
            op["_project_raw"] = project
            op["evidence_level"] = ev_level
            op["managed_content"] = _format_project_managed_body(raw_managed, ev_level)
            op["links"] = _normalize_str_list(op.get("links"))
            op["summary"] = _normalize_summary(op.get("summary"))
            op["_raw_managed_content"] = raw_managed
            op["_resolved_rel"] = rel
            op["_resolved_target"] = target
            _preview_dk = _derive_dedupe_key(op)
            _preview_oid = str(op.get("op_id") or "").strip() or _derive_op_id(job, segment_index, op_type, _preview_dk)
            if not store.is_op_applied(_preview_oid):
                req_hash = _check_hash_conflict(
                    rel=rel,
                    target=target,
                    expected_hash=expected_hash,
                    snapshot_hashes=snapshot_hashes,
                    initial_snapshot_hashes=initial_snapshot_hashes,
                    trusted_post_write_hashes=trusted_post_write_hashes,
                )
                pre_lock_checks.append((target, rel, req_hash))

        elif op_type == "hot_update":
            content = str(op.get("content") or "").strip()
            if not content:
                raise BatchValidationError(f"operation[{idx}] hot_update 缺少 content")
            if len(content) > config.memory.hot_max_chars:
                raise BatchValidationError(
                    f"operation[{idx}] hot_update 超出字符上限 ({len(content)} > {config.memory.hot_max_chars})"
                )
            _assert_first_person_perspective(idx, "hot_update", content, config=config)
            rel = "10_Working/HOT.md"
            target = _assert_safe_profile_subpath(config, rel)
            expected_hash = str(op.get("expected_hash") or "").strip()
            op["_resolved_rel"] = rel
            op["_resolved_target"] = target
            _preview_dk = _derive_dedupe_key(op)
            _preview_oid = str(op.get("op_id") or "").strip() or _derive_op_id(job, segment_index, op_type, _preview_dk)
            if not store.is_op_applied(_preview_oid):
                req_hash = _check_hash_conflict(
                    rel=rel,
                    target=target,
                    expected_hash=expected_hash,
                    snapshot_hashes=snapshot_hashes,
                    initial_snapshot_hashes=initial_snapshot_hashes,
                    trusted_post_write_hashes=trusted_post_write_hashes,
                )
                pre_lock_checks.append((target, rel, req_hash))

        elif op_type == "handoff_upsert":
            task_key = str(op.get("task_key") or "").strip()
            status = str(op.get("status") or "open").strip()
            summary = str(op.get("summary") or "").strip()
            if not task_key or not summary:
                raise BatchValidationError(f"operation[{idx}] handoff_upsert 缺少 task_key 或 summary")
            if len(summary) > MAX_HANDOFF_SUMMARY_CHARS:
                raise BatchValidationError(
                    f"operation[{idx}] handoff_upsert summary 超出字符上限 ({len(summary)} > {MAX_HANDOFF_SUMMARY_CHARS})"
                )
            rel = "10_Working/.state/handoff.json"
            _assert_no_symlink_escape(config, rel)
            op["task_key"] = task_key
            op["status"] = status
            op["summary"] = summary
            op["_resolved_rel"] = rel

        elif op_type == "diary_append":
            ledger = str(op.get("ledger") or "").strip().lower()
            content = strip_wander_prefix(str(op.get("content") or ""))
            occurred_hint = " ".join(
                str(op.get("occurred_hint") or "").replace(")", "").replace("(", "").split()
            ).strip()[:40]
            if ledger not in ("public", "private"):
                raise BatchValidationError(f"operation[{idx}] 非法 diary ledger: {ledger!r}")
            if not content:
                raise BatchValidationError(f"operation[{idx}] diary_append 缺少 content")
            _assert_first_person_perspective(idx, "diary_append", content, config=config)
            if len(content) > MAX_DIARY_CHARS:
                raise BatchValidationError(
                    f"operation[{idx}] diary_append 超出字符上限 ({len(content)} > {MAX_DIARY_CHARS})"
                )
            if ledger == "private" and config.memory.diary_gate:
                raise DiaryGateError("private diary gate is enabled")
            target_dt = _resolve_diary_datetime(op, job, matched_events, eff_clock, config=config)
            date_str = target_dt.strftime("%Y-%m-%d")
            rel = diary_rel_path(config, ledger, date_str)
            _assert_no_symlink_escape(config, rel)
            op["ledger"] = ledger
            op["content"] = content
            op["occurred_hint"] = occurred_hint
            op["_resolved_dt"] = target_dt
            op["_resolved_date"] = date_str
            op["_resolved_rel"] = rel
            refs_digest = sha256_text("|".join(canonical_refs))[:24]
            slot_key = (ledger, op["kind"], date_str, refs_digest)
            op["_diary_slot"] = diary_slot_counts.get(slot_key, 0)
            diary_slot_counts[slot_key] = op["_diary_slot"] + 1

        elif op_type == "box_send":
            body = " ".join(str(op.get("content") or "").split())
            if not body:
                raise BatchValidationError(f"operation[{idx}] box_send 缺少 content")
            if len(body) > MAX_BOX_ITEM_CHARS:
                raise BatchValidationError(
                    f"operation[{idx}] box_send 超出字符上限 ({len(body)} > {MAX_BOX_ITEM_CHARS})"
                )
            op["content"] = body
            op["_resolved_date"] = _resolve_box_date(op, eff_clock)
            op["_resolved_rel"] = BOX_REL

        elif op_type == "box_receive":
            raw_indexes = op.get("indexes")
            if isinstance(raw_indexes, (int, str)):
                raw_indexes = [raw_indexes]
            indexes: list[int] = []
            for item in raw_indexes or []:
                try:
                    value = int(item)
                except (TypeError, ValueError):
                    continue
                if value not in indexes:
                    indexes.append(value)
            if not indexes:
                raise BatchValidationError(f"operation[{idx}] box_receive 缺少 indexes")
            note = " ".join(str(op.get("note") or "").split())[:MAX_BOX_NOTE_CHARS]
            op["indexes"] = indexes
            op["note"] = note
            op["_resolved_date"] = _resolve_box_date(op, eff_clock)
            op["_resolved_rel"] = BOX_REL

        elif op_type in COGNITION_OP_TYPES:
            cog_rel = f"20_LongTerm/Entities/{cognition_filename}"
            _assert_no_symlink_escape(config, cog_rel)
            cog_texts = [
                str(op.get(fld) or "")
                for fld in ("title", "body", "content", "stance", "trap", "pivot", "side_a", "side_b", "statement")
                if op.get(fld)
            ]
            for child in (op.get("children") or []):
                if isinstance(child, dict):
                    cog_texts.extend(
                        str(child.get(fld) or "")
                        for fld in ("title", "body", "content", "stance", "trap", "pivot")
                        if child.get(fld)
                    )
            if cog_texts:
                _assert_first_person_perspective(idx, op_type, "\n".join(cog_texts), config=config)
            op["_resolved_rel"] = cog_rel

        dedupe_key = _derive_dedupe_key(op)
        op_id = str(op.get("op_id") or "").strip() or _derive_op_id(job, segment_index, op_type, dedupe_key)
        op["_op_id"] = op_id
        op["_dedupe_key"] = dedupe_key
        validated_ops.append(op)

    if dry_run:
        return ApplySummary(
            outcome="operations",
            applied_count=0,
            skipped_dedupe_count=0,
            reindexed=False,
            operations=[
                {
                    "op_id": op["_op_id"],
                    "op_type": op["op_type"],
                    "target_rel": op["_resolved_rel"],
                    "dedupe_key": op["_dedupe_key"],
                    "dry_run": True,
                }
                for op in validated_ops
            ],
        )

    lock = write_lock or threading.Lock()
    applied_count = 0
    skipped_dedupe = 0
    diary_rate_limited = 0
    touched_non_diary = False
    touched_project = False
    op_records: list[dict[str, Any]] = []
    post_write_hashes: dict[str, str] = {}
    # 写入改动登记：rel -> (写入前正文, 写入后正文)，收尾时据此刷新小节引用戳与纠错级联失效
    written_pages: dict[str, tuple[str, str]] = {}
    retraction_events: list[tuple[str, str, str]] = []

    with lock:
        # 写入前在 broker 写锁下复检租约权威性与所有目标文件哈希
        if lease_check is not None and not lease_check():
            raise LeaseMismatchError(f"任务 {job.job_id} 租约已失效，中止写入")

        seen_targets_in_batch: set[str] = set()
        for target_p, rel, req_hash in pre_lock_checks:
            if rel in seen_targets_in_batch:
                continue
            seen_targets_in_batch.add(rel)
            if req_hash is None:
                if target_p.exists() and not _is_proactive_owned_note(target_p):
                    raise ConflictError(f"写锁复检冲突：目标 {rel} 在校验后被外部创建")
            else:
                if not target_p.exists():
                    raise ConflictError(f"写锁复检冲突：目标 {rel} 在校验后已消失")
                actual_hash = sha256_text(target_p.read_text(encoding="utf-8"))
                if actual_hash != req_hash:
                    raise ConflictError(
                        f"写锁复检冲突拒绝覆盖 {rel}: expected={req_hash[:12]} actual={actual_hash[:12]}"
                    )

        diary_used_times: dict[str, set[str]] = {}
        try:
            for op in validated_ops:
                op_id = op["_op_id"]
                op_type = op["op_type"]
                dedupe_key = op["_dedupe_key"]
                rel = op["_resolved_rel"]

                # 仅按 op_id 检查当前任务重放幂等；状态类不作全局历史内容去重，避免抑制 A->B->A
                if store.is_op_applied(op_id):
                    skipped_dedupe += 1
                    op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_dedupe"})
                    continue

                if op_type == "diary_append":
                    op_kind = str(op.get("kind") or "daily")
                    op_occ_hint = str(op.get("occurred_hint") or "").strip()
                    diary_target = _assert_no_symlink_escape(config, rel)
                    if rel not in diary_used_times:
                        diary_used_times[rel] = _existing_diary_timestamps(diary_target)
                    journal = store.get_adapter_cursor("diary_journal", dedupe_key)
                    norm_new = " ".join(op["content"].split())
                    if journal is not None:
                        prev_content = str(journal.get("content") or "")
                        prev_kind = str(journal.get("kind") or "daily")
                        prev_occ = str(journal.get("occurred_hint") or "").strip()
                        if (
                            " ".join(strip_wander_prefix(prev_content).split()) == norm_new
                            and prev_kind == op_kind
                            and prev_occ == op_occ_hint
                        ):
                            store.record_applied_op(
                                op_id=op_id,
                                job_id=job.job_id,
                                job_idempotency_key=job.idempotency_key,
                                op_type=op_type,
                                dedupe_key=dedupe_key,
                                target_path=rel,
                                target_date=op["_resolved_date"],
                                source_refs=op["source_refs"],
                            )
                            skipped_dedupe += 1
                            op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_dedupe"})
                            continue
                        eff_dt = _allocate_unique_diary_dt(op["_resolved_dt"], diary_used_times[rel])
                        eff_author = _resolve_diary_author(job, op.get("_matched_events") or [])
                        if _replace_diary_auto_entry(
                            diary_target,
                            prev_content,
                            op["content"],
                            now_dt=eff_dt,
                            old_kind=prev_kind,
                            new_kind=op_kind,
                            author=eff_author,
                            occurred_hint=op_occ_hint,
                        ):
                            store.set_adapter_cursor(
                                "diary_journal",
                                dedupe_key,
                                {
                                    "target_path": rel,
                                    "target_date": op["_resolved_date"],
                                    "content": op["content"],
                                    "kind": op_kind,
                                    "occurred_hint": op_occ_hint,
                                    "op_id": op_id,
                                },
                            )
                            store.record_applied_op(
                                op_id=op_id,
                                job_id=job.job_id,
                                job_idempotency_key=job.idempotency_key,
                                op_type=op_type,
                                dedupe_key=dedupe_key,
                                target_path=rel,
                                target_date=op["_resolved_date"],
                                source_refs=op["source_refs"],
                            )
                            applied_count += 1
                            op_records.append(
                                {"op_id": op_id, "op_type": op_type, "status": "updated", "target_rel": rel}
                            )
                            continue

                    if _diary_contains_exact_entry(
                        config,
                        op["ledger"],
                        op["_resolved_date"],
                        op["content"],
                        kind=op_kind,
                    ):
                        store.set_adapter_cursor(
                            "diary_journal",
                            dedupe_key,
                            {
                                "target_path": rel,
                                "target_date": op["_resolved_date"],
                                "content": op["content"],
                                "kind": op_kind,
                                "occurred_hint": op_occ_hint,
                                "op_id": op_id,
                            },
                        )
                        store.record_applied_op(
                            op_id=op_id,
                            job_id=job.job_id,
                            job_idempotency_key=job.idempotency_key,
                            op_type=op_type,
                            dedupe_key=dedupe_key,
                            target_path=rel,
                            target_date=op["_resolved_date"],
                            source_refs=op["source_refs"],
                        )
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_crash_idempotent"})
                        continue

                    eff_dt = _allocate_unique_diary_dt(op["_resolved_dt"], diary_used_times[rel])
                    eff_author = _resolve_diary_author(job, op.get("_matched_events") or [])
                    diary_kwargs: dict[str, Any] = {
                        "ledger": op["ledger"],
                        "content": op["content"],
                        "author": eff_author,
                        "kind": op_kind,
                        "can_casual": False,
                        "now": eff_dt,
                    }
                    if op_occ_hint:
                        diary_kwargs["occurred_hint"] = op_occ_hint
                    try:
                        diary_res = append_diary(config, **diary_kwargs)
                    except TypeError:
                        diary_kwargs.pop("occurred_hint", None)
                        diary_res = append_diary(config, **diary_kwargs)
                    if diary_res.get("skipped_duplicate"):
                        skipped_dedupe += 1
                        op_records.append(
                            {"op_id": op_id, "op_type": op_type, "status": "skipped_duplicate", "target_rel": rel}
                        )
                        continue
                    if diary_res.get("skipped_limit"):
                        skipped_dedupe += 1
                        diary_rate_limited += 1
                        op_records.append(
                            {"op_id": op_id, "op_type": op_type, "status": "skipped_limit", "target_rel": rel}
                        )
                        continue
                    store.set_adapter_cursor(
                        "diary_journal",
                        dedupe_key,
                        {
                            "target_path": rel,
                            "target_date": op["_resolved_date"],
                            "content": op["content"],
                            "kind": op_kind,
                            "occurred_hint": op_occ_hint,
                            "op_id": op_id,
                        },
                    )

                elif op_type == "longterm_upsert":
                    note_type = str(op["note_type"]).strip().lower()
                    title = str(op["title"]).strip()
                    content = str(op["content"]).strip()
                    scope = str(op.get("scope") or "global").strip().lower()
                    fact_key = str(op.get("fact_key") or "").strip() or None
                    merge_into = op.get("_merge_into")

                    if op.get("_needs_seq_alloc"):
                        # 写锁内重新解析（避免同批次前序 op 已新建同名/同键文件，并在锁内单调分配序号）
                        locked_rel = _find_existing_fact_key_path(config, fact_key) if fact_key else None
                        if locked_rel is None:
                            locked_rel = _resolve_merge_route(
                                config, note_type, merge_into, op.get("section_key")
                            )
                        if locked_rel is None:
                            locked_rel = _find_exact_title_target_path(config, note_type, title)
                        if locked_rel is not None:
                            rel = locked_rel
                        else:
                            seq = _allocate_next_seq(config, note_type)
                            rel = f"{_LONGTERM_DIRS[note_type]}/{_build_new_note_filename(note_type, title, seq=seq)}"
                        target = _assert_safe_profile_subpath(config, rel, check_naming=True)
                        op["_resolved_rel"] = rel
                        op["_resolved_target"] = target
                    else:
                        target = op["_resolved_target"]

                    existing = target.read_text(encoding="utf-8") if target.exists() else None
                    session_sources = _extract_session_sources(op["source_refs"])
                    if not session_sources:
                        # source_refs 可能是「短事件 id」（如 turn:12），抽不出会话标识；
                        # 这时从命中的事件本身取 session_id，别让「来源」整节凭空消失。
                        seen_sids: set[str] = set()
                        for _ev in op.get("_matched_events") or []:
                            _sid = str(getattr(_ev, "session_id", "") or "").strip()
                            if not _sid or _sid in seen_sids:
                                continue
                            seen_sids.add(_sid)
                            session_sources.append(
                                (display_client_id(str(getattr(_ev, "client", ""))) or "hermes", _sid)
                            )
                    extra_excludes: set[str] = set()
                    if scope == "project":
                        extra_excludes.add(str(op.get("_project_raw") or ""))
                        extra_excludes.add(str(op.get("_project_stem") or ""))
                    candidate_links, exclude_names = _collect_candidate_links(
                        config,
                        op_links=list(op.get("links") or []),
                        title=title,
                        content=content,
                        self_rel=rel,
                        self_stem=target.stem,
                        extra_excludes=extra_excludes,
                    )

                    if scope == "project":
                        proj_title = str(op.get("_project_raw") or op.get("_project_stem") or title)
                        if existing is None:
                            fm_proj: dict[str, Any] = {
                                "type": "project",
                                "title": proj_title,
                                "summary": op.get("summary") or _derive_note_summary(content),
                                "proactive_owned": True,
                                "created": today_str,
                                "updated": today_str,
                                "source": op["_trusted_source"],
                                "domain": op["_trusted_domain"],
                                "status": "active",
                                "evidence_level": op["evidence_level"],
                            }
                            if fact_key:
                                fm_proj["fact_key"] = fact_key
                            proj_keys = _merge_str_list_ordered([], _normalize_str_list(op.get("keys")))
                            if proj_keys:
                                fm_proj["keys"] = proj_keys
                            proj_tags = _merge_str_list_ordered([], _normalize_str_list(op.get("tags")))
                            if proj_tags:
                                fm_proj["tags"] = proj_tags
                            proj_refs = _merge_str_list_ordered([], op["source_refs"], limit=MAX_SOURCE_REFS)
                            if proj_refs:
                                fm_proj["source_refs"] = proj_refs
                            link_lines = _merge_link_lines([], candidate_links, exclude_names=exclude_names)
                            source_lines = _format_source_lines(session_sources)
                            managed_body = _render_managed_sections(
                                "",
                                [_ManagedSection(heading=title, body=content, section_key=op.get("section_key"))],
                                link_lines,
                                source_lines,
                            )
                            header = f"{_dump_frontmatter(fm_proj)}\n# {proj_title}\n\n"
                            rendered = _merge_managed_block(None, default_header=header, managed_body=managed_body)
                        else:
                            rendered = _format_longterm_note_content(
                                existing_text=existing,
                                note_type="project",
                                title=title,
                                content=content,
                                keys=_normalize_str_list(op.get("keys")),
                                tags=_normalize_str_list(op.get("tags")),
                                fact_key=fact_key,
                                evidence_level=op["evidence_level"],
                                source_refs=op["source_refs"],
                                trusted_source=op["_trusted_source"],
                                trusted_domain=op["_trusted_domain"],
                                today_str=today_str,
                                candidate_links=candidate_links,
                                exclude_link_names=exclude_names,
                                session_sources=session_sources,
                                as_section=True,
                                section_key=op.get("section_key"),
                                summary=op.get("summary"),
                                fact_kind=str(op.get("fact_kind") or "observed"),
                            )
                        touched_project = True
                    else:
                        is_state_target = (
                            note_type == "state"
                            or rel.replace("\\", "/") == "20_LongTerm/Entities/STATE.md"
                        )
                        # ADR 防复盘误覆盖护栏：禁止无 section_key 整篇覆写既有 ADR，
                        # 以及禁止直接覆写/废止既有 ADR 已有小节结论；改为落草案 + 发高优 notice 等人工确认。
                        rel_norm = rel.replace("\\", "/")
                        is_existing_adr = (
                            note_type == "decision"
                            and existing is not None
                            and rel_norm.startswith("20_LongTerm/Decisions/ADR-")
                        )
                        if is_existing_adr:
                            sec_key_clean = str(op.get("section_key") or "").strip()
                            block_reason = ""
                            if not sec_key_clean:
                                block_reason = "missing_section_key"
                            else:
                                existing_sec_keys = {
                                    m.group(1).strip()
                                    for m in re.finditer(r"<!--\s*section_key:\s*(.+?)\s*-->", existing)
                                }
                                existing_headings = {
                                    normalize_note_title(m.group(1))
                                    for m in re.finditer(r"(?m)^###\s+(.+?)\s*$", existing)
                                }
                                if sec_key_clean in existing_sec_keys or normalize_note_title(title) in existing_headings:
                                    block_reason = "overwrite_existing_section"
                            if block_reason:
                                try:
                                    from agentbrain.conflicts import append_notice

                                    proposal_path = config.broker.state_dir / "adr_proposals.jsonl"
                                    proposal_path.parent.mkdir(parents=True, exist_ok=True)
                                    proposal_rec = {
                                        "ts": eff_clock.now_utc().isoformat(),
                                        "job_id": job.job_id,
                                        "target_rel": rel_norm,
                                        "reason": block_reason,
                                        "title": title,
                                        "section_key": sec_key_clean,
                                        "summary": str(op.get("summary") or ""),
                                        "content": content,
                                        "source_refs": list(op["source_refs"]),
                                    }
                                    with proposal_path.open("a", encoding="utf-8", newline="\n") as pf:
                                        pf.write(json.dumps(proposal_rec, ensure_ascii=False) + "\n")
                                    append_notice(
                                        config.broker.state_dir / "notices.jsonl",
                                        kind="severe",
                                        text=(
                                            f"复盘拟修改既有决策 {Path(rel_norm).stem}"
                                            f"（{sec_key_clean or title}），已拦截原页覆盖，提案已存 adr_proposals.jsonl"
                                        ),
                                    )
                                except Exception:  # noqa: BLE001
                                    pass
                                store.record_applied_op(
                                    op_id=op_id,
                                    job_id=job.job_id,
                                    job_idempotency_key=job.idempotency_key,
                                    op_type=op_type,
                                    dedupe_key=dedupe_key,
                                    target_path=rel,
                                    target_date=today_str,
                                    source_refs=op["source_refs"],
                                )
                                skipped_dedupe += 1
                                op_records.append(
                                    {
                                        "op_id": op_id,
                                        "op_type": op_type,
                                        "status": "blocked_adr_guard",
                                        "target_rel": rel,
                                        "reason": block_reason,
                                    }
                                )
                                continue
                        rendered = _format_longterm_note_content(
                            existing_text=existing,
                            note_type=note_type,
                            title=title,
                            content=content,
                            keys=_normalize_str_list(op.get("keys")),
                            tags=_normalize_str_list(op.get("tags")),
                            fact_key=fact_key,
                            evidence_level=op["evidence_level"],
                            source_refs=op["source_refs"],
                            trusted_source=op["_trusted_source"],
                            trusted_domain=op["_trusted_domain"],
                            today_str=today_str,
                            candidate_links=candidate_links,
                            exclude_link_names=exclude_names,
                            session_sources=session_sources,
                            section_key=op.get("section_key"),
                            summary=op.get("summary"),
                            record_deprecated=not is_state_target,
                            fact_kind=str(op.get("fact_kind") or "observed"),
                        )

                    if existing is not None and existing == rendered:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    if existing is not None:
                        managed_old_blk = _extract_managed_block(existing)
                        managed_new_blk = _extract_managed_block(rendered)
                        old_pre, old_secs, _ = _parse_managed_sections(managed_old_blk)
                        new_pre, _new_secs, _ = _parse_managed_sections(managed_new_blk)
                        matched_old_idx = _find_matching_section_index(old_secs, title, op.get("section_key"))
                        if matched_old_idx is not None:
                            old_sec_obj = old_secs[matched_old_idx]
                            old_active_txt, _ = _split_section_body_and_deprecated(old_sec_obj.body)
                            if old_active_txt and " ".join(old_active_txt.split()) != " ".join(content.split()):
                                retraction_events.append(
                                    (
                                        rel.replace("\\", "/"),
                                        str(op.get("section_key") or old_sec_obj.section_key or ""),
                                        old_active_txt,
                                    )
                                )
                        elif old_pre and " ".join(old_pre.split()) != " ".join(new_pre.split()):
                            retraction_events.append((rel.replace("\\", "/"), "", old_pre))
                    # 日常轨迹暗渠（LifeLog）：仅监听 STATE.md 流动槽位（不含「现在」与 FACT 事实页），
                    # 只把真正被删改且日记里未提过的句子沉入 30_Diary/LifeLog/YYYY/MM.md
                    if existing is not None and scope != "project":
                        try:
                            from agentbrain.lifelog import capture_daily_lifelog, is_daily_lifelog_target

                            sec_key_opt = op.get("section_key")
                            if is_daily_lifelog_target(rel, section_key=sec_key_opt, title=title):
                                managed_old = _extract_managed_block(existing)
                                if managed_old:
                                    _pre, old_secs, _lnk = _parse_managed_sections(managed_old)
                                    norm_t = normalize_note_title(title)
                                    old_body_matched = ""
                                    for s in old_secs:
                                        if sec_key_opt and s.section_key and s.section_key == sec_key_opt:
                                            old_body_matched = s.body
                                            break
                                        if normalize_note_title(s.heading) == norm_t:
                                            old_body_matched = s.body
                                            break
                                    if old_body_matched:
                                        capture_daily_lifelog(
                                            config,
                                            rel_path=rel,
                                            section_key=sec_key_opt,
                                            title=title,
                                            old_section_body=old_body_matched,
                                            new_section_body=content,
                                            event_date=today_str,
                                        )
                        except Exception:  # noqa: BLE001
                            pass
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(target, rendered)
                    post_write_hashes[rel] = sha256_text(rendered)
                    written_pages[rel] = (existing or "", rendered)
                    touched_non_diary = True

                elif op_type in ("box_send", "box_receive"):
                    # BOX.md 是「交换盒」：只动收件/发件两节，保险柜一个字节都不碰
                    box_file = box_path(config.profile_dir)
                    existing_box = box_file.read_text(encoding="utf-8") if box_file.is_file() else DEFAULT_BOX_TEXT
                    if op_type == "box_send":
                        rendered = append_outbox(existing_box, op["content"], op["_resolved_date"])
                    else:
                        rendered, _picked = mark_received(
                            existing_box,
                            list(op["indexes"]),
                            str(op.get("note") or ""),
                        )
                    if rendered == existing_box:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    box_file.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(box_file, rendered)
                    post_write_hashes[rel] = sha256_text(rendered)
                    written_pages[rel] = (existing_box, rendered)
                    touched_non_diary = True

                elif op_type == "project_update":
                    target = op["_resolved_target"]
                    existing = target.read_text(encoding="utf-8") if target.exists() else None
                    title = str(op.get("title") or op.get("_project_raw") or op["project"])
                    session_sources = _extract_session_sources(op["source_refs"])
                    if not session_sources:
                        seen_sids: set[str] = set()
                        for _ev in op.get("_matched_events") or []:
                            _sid = str(getattr(_ev, "session_id", "") or "").strip()
                            if not _sid or _sid in seen_sids:
                                continue
                            seen_sids.add(_sid)
                            session_sources.append(
                                (display_client_id(str(getattr(_ev, "client", ""))) or "hermes", _sid)
                            )
                    candidate_links, exclude_names = _collect_candidate_links(
                        config,
                        op_links=list(op.get("links") or []),
                        title=title,
                        content=op["managed_content"],
                        self_rel=rel,
                        self_stem=target.stem,
                        extra_excludes={str(op.get("project") or ""), str(op.get("_project_raw") or "")},
                    )
                    existing_managed = _extract_managed_block(existing) if existing is not None else None
                    _, existing_sections, existing_links = _parse_managed_sections(existing_managed)
                    link_lines = _merge_link_lines(existing_links, candidate_links, exclude_names=exclude_names)
                    source_lines = _format_source_lines(session_sources)
                    managed_body = _render_managed_sections(
                        op["managed_content"],
                        existing_sections,
                        link_lines,
                        source_lines,
                    )

                    explicit_summary = op.get("summary")
                    derived_summary = _derive_note_summary(op["managed_content"])
                    if existing is None:
                        fm_new: dict[str, Any] = {
                            "type": "project",
                            "title": title,
                            "summary": explicit_summary or derived_summary,
                            "proactive_owned": True,
                            "created": today_str,
                            "updated": today_str,
                            "status": "active",
                        }
                        proj_refs = _merge_str_list_ordered([], op["source_refs"], limit=MAX_SOURCE_REFS)
                        if proj_refs:
                            fm_new["source_refs"] = proj_refs
                        default_header = f"{_dump_frontmatter(fm_new)}\n# {title}\n\n"
                        merged = _merge_managed_block(
                            None,
                            default_header=default_header,
                            managed_body=managed_body,
                        )
                    else:
                        fm_cur, body_cur = _parse_frontmatter_and_body(existing)
                        if not fm_cur.get("type"):
                            fm_cur["type"] = "project"
                        if not fm_cur.get("title"):
                            fm_cur["title"] = title
                        if explicit_summary and str(fm_cur.get("summary") or "").strip() != explicit_summary:
                            fm_cur["summary"] = explicit_summary
                        elif not str(fm_cur.get("summary") or "").strip() and derived_summary:
                            fm_cur["summary"] = derived_summary
                        if not fm_cur.get("created"):
                            fm_cur["created"] = today_str
                        fm_cur["updated"] = today_str
                        if not fm_cur.get("status"):
                            fm_cur["status"] = "active"
                        merged_refs = _merge_str_list_ordered(
                            fm_cur.get("source_refs"),
                            op["source_refs"],
                            limit=MAX_SOURCE_REFS,
                        )
                        if merged_refs:
                            fm_cur["source_refs"] = merged_refs
                        merged_body = _merge_managed_block(
                            body_cur.lstrip("\r\n"),
                            default_header=f"# {fm_cur.get('title') or title}\n\n",
                            managed_body=managed_body,
                        )
                        merged = f"{_dump_frontmatter(fm_cur)}\n{merged_body}"
                    if existing is not None and existing == merged:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    if existing is not None and existing_managed:
                        old_proj_pre, _, _ = _parse_managed_sections(existing_managed)
                        old_proj_clean = "\n".join(
                            ln for ln in old_proj_pre.splitlines() if not _PROJECT_EV_LINE_RE.match(ln)
                        ).strip()
                        new_proj_clean = str(op.get("_raw_managed_content") or "").strip()
                        if old_proj_clean and " ".join(old_proj_clean.split()) != " ".join(new_proj_clean.split()):
                            retraction_events.append((rel.replace("\\", "/"), "", old_proj_clean))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(target, merged)
                    post_write_hashes[rel] = sha256_text(merged)
                    written_pages[rel] = (existing or "", merged)
                    touched_non_diary = True
                    touched_project = True

                elif op_type in COGNITION_OP_TYPES:
                    try:
                        from agentbrain import cognition as _cognition_mod
                    except ImportError:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_cognition"})
                        continue
                    clean_cog_op = {k: v for k, v in op.items() if not str(k).startswith("_")}
                    valid_human_refs = list(op.get("_valid_human_refs") or [])
                    cog_target = config.profile_dir / rel
                    cog_before = cog_target.read_text(encoding="utf-8") if cog_target.is_file() else ""
                    apply_cog_fn = getattr(_cognition_mod, "apply_cognition_operations", None)
                    if not callable(apply_cog_fn):
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_cognition"})
                        continue
                    cog_kwargs: dict[str, Any] = {"has_human_source": bool(valid_human_refs)}
                    try:
                        if "now_utc" in inspect.signature(apply_cog_fn).parameters:
                            cog_kwargs["now_utc"] = eff_clock.now_utc()
                    except (TypeError, ValueError):
                        cog_kwargs["now_utc"] = eff_clock.now_utc()
                    cog_applied = int(apply_cog_fn(config, [clean_cog_op], **cog_kwargs) or 0)
                    if cog_applied <= 0:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    if cog_target.is_file():
                        cog_after = cog_target.read_text(encoding="utf-8")
                        post_write_hashes[rel] = sha256_text(cog_after)
                        written_pages[rel] = (cog_before, cog_after)
                    touched_non_diary = True

                elif op_type == "hot_update":
                    target = op["_resolved_target"]
                    desired_hot = str(op["content"]).strip() + "\n"
                    if target.exists() and target.read_text(encoding="utf-8") == desired_hot:
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write_text(target, desired_hot)
                    post_write_hashes[rel] = sha256_text(desired_hot)
                    touched_non_diary = True

                elif op_type == "handoff_upsert":
                    h_data = read_handoff(config)
                    existing_task = next(
                        (
                            t
                            for t in (h_data.get("tasks") or [])
                            if isinstance(t, dict) and str(t.get("task_key") or "") == op["task_key"]
                        ),
                        None,
                    )
                    desired_steps = list(op.get("next_steps") or [])
                    desired_files = list(op.get("touched_files") or [])
                    if (
                        existing_task is not None
                        and str(existing_task.get("status") or "") == op["status"]
                        and str(existing_task.get("summary") or "") == op["summary"]
                        and list(existing_task.get("next_steps") or []) == desired_steps
                        and list(existing_task.get("touched_files") or []) == desired_files
                    ):
                        skipped_dedupe += 1
                        op_records.append({"op_id": op_id, "op_type": op_type, "status": "skipped_no_change"})
                        continue
                    upsert_handoff(
                        config,
                        task_key=op["task_key"],
                        status=op["status"],
                        summary=op["summary"],
                        next_steps=op.get("next_steps"),
                        touched_files=op.get("touched_files"),
                        updated_by="proactive",
                    )
                    touched_non_diary = True

                store.record_applied_op(
                    op_id=op_id,
                    job_id=job.job_id,
                    job_idempotency_key=job.idempotency_key,
                    op_type=op_type,
                    dedupe_key=dedupe_key,
                    target_path=rel,
                    target_date=op.get("_resolved_date"),
                    source_refs=op["source_refs"],
                )
                applied_count += 1
                op_records.append({"op_id": op_id, "op_type": op_type, "status": "applied", "target_rel": rel})

            if touched_project:
                _regenerate_project_overview(config)

            reindexed = False
            if touched_non_diary:
                reindex(config)
                reindexed = True

            if written_pages:
                # 复盘写入算「被引用」：正文有变化的小节同时推进 last_ref_us / last_update_us，
                # 否则刚写进去的内容会因为「很久没被检索」被 14 天时效退役。
                try:
                    from agentbrain.index import section_snapshot, touch_sections_access

                    changed_refs: list[tuple[str, str]] = []
                    for writ_rel, (before_text, after_text) in written_pages.items():
                        stem = Path(writ_rel).stem
                        snap_before = section_snapshot(before_text, stem)
                        snap_after = section_snapshot(after_text, stem)
                        for sec_key, sec_val in snap_after.items():
                            if snap_before.get(sec_key) != sec_val:
                                changed_refs.append((writ_rel, sec_key))
                    if changed_refs:
                        touch_sections_access(config, changed_refs, as_update=True)
                except Exception:  # noqa: BLE001
                    pass
        except OSError as exc:
            if applied_count > 0:
                msg = (
                    f"批量写入中途发生 I/O 异常（部分已写：{applied_count} 条已记入 "
                    f"proactive_applied_ops）：{exc}"
                )
                raise OSError(msg) from exc
            raise

    if retraction_events:
        now_ret_utc = eff_clock.now_utc()
        for ret_rel, ret_sec, ret_old in retraction_events:
            try:
                invalidate_impulses_by_retraction(
                    config,
                    note_path=ret_rel,
                    section_key=ret_sec,
                    old_text=ret_old,
                    now_utc=now_ret_utc,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("impulse retraction invalidation skipped/failed", exc_info=True)
            try:
                from agentbrain import cognition as _cog_ret

                notify_fn = getattr(_cog_ret, "notify_retraction", None)
                if callable(notify_fn):
                    notify_fn(
                        config,
                        note_path=ret_rel,
                        section_key=ret_sec,
                        old_text=ret_old,
                    )
            except Exception:  # noqa: BLE001
                _LOGGER.debug("cognition.notify_retraction skipped/failed", exc_info=True)

    if applied_count > 0:
        try:
            from agentbrain.agy_rules import sync_agy_rules

            sync_agy_rules(config)
        except Exception:
            pass

    final_outcome = "applied" if applied_count > 0 else "no_change"
    return ApplySummary(
        outcome=final_outcome,
        applied_count=applied_count,
        skipped_dedupe_count=skipped_dedupe,
        reindexed=reindexed,
        operations=op_records,
        post_write_hashes=post_write_hashes,
        diary_rate_limited_count=diary_rate_limited,
    )
