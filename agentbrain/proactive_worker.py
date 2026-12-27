"""Stage 2 后台评审 Worker：上下文构建、预算分段、OpenAI 兼容 HTTP 模型调用与投影执行。"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agentbrain.archive import (
    apply_archive,
    apply_section_archive,
    plan_archive,
    plan_section_archive,
)
from agentbrain.config import (
    AppConfig,
    ProactiveConfig,
    resolve_effective_model_backend,
    validate_proactive_worker_config,
)
from agentbrain.diary import (
    diary_day_file,
    collect_recent_diary_context,
    collect_today_diary_entries,
    count_diary_entries_for_date,
)
from agentbrain.impulse import resolve_impulse_persona
from agentbrain.index import touch_notes_access
from agentbrain.proactive import ClaimedJob, LeaseMismatchError, ProactiveStore, StoredEvent
from agentbrain.proactive_apply import (
    COGNITION_OP_TYPES,
    MAX_BATCH_OPS,
    ApplySummary,
    BatchValidationError,
    ConflictError,
    sha256_text,
    validate_and_apply_batch,
)
from agentbrain.proactive_clock import Clock, SystemClock, dt_to_us, ensure_utc
from agentbrain.proactive_hermes import HermesBridgeError, call_hermes_framework_model
from agentbrain.proactive_redaction import escape_untrusted_evidence, redact_secrets
from agentbrain.prompt_lib import PromptAssetError, load_prompt, load_soul
from agentbrain.retrieve import search_notes
from agentbrain.section_audit import run_section_audit

_EXCLUDED_CONTEXT_PREFIXES = ("30_Diary/", "30_Diary\\", "SOUL.md", "USER.md", "RULES.md")
_LOGGER = logging.getLogger(__name__)

_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
# 时段边界：(起始小时, 结束小时(不含), 名称)；按系统本地时区判定
_PERIOD_BOUNDS = (
    (0, 5, "凌晨"),
    (5, 8, "清晨"),
    (8, 11, "上午"),
    (11, 13, "中午"),
    (13, 17, "下午"),
    (17, 19, "傍晚"),
    (19, 23, "晚上"),
    (23, 24, "深夜"),
)


def time_period(hour: int) -> str:
    """把 0–23 的小时映射成中文时段（模型据此决定「早上/下午/夜里」的口径）。"""
    h = int(hour) % 24
    for lo, hi, name in _PERIOD_BOUNDS:
        if lo <= h < hi:
            return name
    return ""


def format_local_now(now: dt.datetime | None = None) -> str:
    """注入 prompt 的本地时钟行，例如 `now=2026-11-29 17:05 周六 时段=傍晚`。

    `now` 缺省取当前 UTC 时刻再转本机时区；传入的 naive/带时区值都会被转成本地时区。
    """
    moment = now or dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.timezone.utc)
    local = moment.astimezone()
    return (
        f"now={local.strftime('%Y-%m-%d %H:%M')} "
        f"{_WEEKDAY_CN[local.weekday()]} 时段={time_period(local.hour)}"
    )


def format_local_sent_at(occurred_at_us: int | None) -> str:
    """事件发送时刻（本地时区）→ `MM-DD HH:MM:SS`；非法值返回空串。"""
    try:
        stamp = dt.datetime.fromtimestamp(int(occurred_at_us) / 1_000_000)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    return stamp.strftime("%m-%d %H:%M:%S")



_FRONTMATTER_BLOCK_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)
_MANAGED_COMMENT_RE = re.compile(r"(?m)^<!--\s*agentbrain:managed:(?:start|end)\s*-->\s*$\n?")
_SECTION_KEY_COMMENT_RE = re.compile(r"<!--\s*section_key:\s*(.+?)\s*-->")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_DEPRECATED_LINE_RE = re.compile(r"(?m)^\s*>\s*已废止[^\n]*\n?")
_TAIL_META_SECTIONS_RE = re.compile(r"(?ms)^##\s*(?:关联|来源)[^\n]*\n.*?(?=^##\s|\Z)")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_PREVIEW_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_PREVIEW_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_MAX_PREVIEW_SECTION_KEYS = 120


def _preview_grams(text: str) -> set[str]:
    """提取 CJK 二元组与长度>=2 的 ASCII 词，用于小节级相关性打分。"""
    sample = str(text or "").lower()
    grams: set[str] = set()
    for run in _PREVIEW_CJK_RUN_RE.findall(sample):
        if len(run) == 1:
            grams.add(run)
        else:
            for i in range(len(run) - 1):
                grams.add(run[i : i + 2])
    for tok in _PREVIEW_ASCII_TOKEN_RE.findall(sample):
        grams.add(tok)
    return grams


def _parse_preview_sections(body_with_keys: str) -> list[tuple[str, str, str]]:
    """从已剥离 frontmatter / 已废止 / 关联来源 的正文中解析 ### 小节，返回 [(heading, key, clean_body)]。"""
    sections: list[tuple[str, str, str]] = []
    cur_heading: str | None = None
    cur_key = ""
    buf: list[str] = []

    def _flush() -> None:
        if cur_heading is None:
            return
        sec_text = _HTML_COMMENT_RE.sub("", "\n".join(buf))
        sec_text = _MULTI_NL_RE.sub("\n\n", sec_text).strip()
        sections.append((cur_heading, cur_key, sec_text))

    for line in body_with_keys.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            _flush()
            cur_heading = stripped[4:].strip()
            cur_key = ""
            buf = []
            continue
        if cur_heading is not None:
            if not cur_key:
                m = _SECTION_KEY_COMMENT_RE.match(stripped)
                if m:
                    cur_key = m.group(1).strip()
                    continue
            buf.append(line)
    _flush()
    return sections


def _select_relevant_sections_body(
    sections: list[tuple[str, str, str]],
    query_text: str,
    body_budget: int,
) -> str:
    """按当前对话事件相关性挑选最匹配的 ### 小节正文；无命中时返回空串由调用方回退。"""
    q_grams = _preview_grams(query_text)
    if not q_grams or not sections or body_budget < 80:
        return ""

    scored: list[tuple[float, int, str, str, str]] = []
    for idx, (heading, key, sec_body) in enumerate(sections):
        if not sec_body:
            continue
        key_leaf = key.split(".", 1)[-1] if "." in key else key
        h_hits = len(_preview_grams(heading) & q_grams)
        k_hits = len(_preview_grams(key_leaf) & q_grams) if key_leaf else 0
        b_grams = _preview_grams(sec_body[:400])
        b_hits = len(b_grams & q_grams)
        if h_hits == 0 and k_hits == 0 and b_hits < 2:
            continue
        # 标题与 section_key 命中高权重，正文命中按 sqrt 长度归一防长段落垄断
        score = k_hits * 3.0 + h_hits * 2.0 + (b_hits / ((len(b_grams) + 4) ** 0.5)) * 2.5
        scored.append((score, idx, heading, key, sec_body))

    if not scored:
        return ""

    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen_blocks: list[str] = []
    used = 0
    for _score, _idx, heading, key, sec_body in scored[:6]:
        header = f"### {heading} ({key})" if key else f"### {heading}"
        block = f"{header}\n{sec_body}"
        sep_len = 2 if chosen_blocks else 0
        remain = body_budget - used - sep_len
        if remain < len(header) + 24:
            if not chosen_blocks and remain > 20:
                chosen_blocks.append(block[: remain - 1].rstrip() + "…")
            break
        if len(block) > remain:
            block = block[: remain - 1].rstrip() + "…"
        chosen_blocks.append(block)
        used += len(block) + sep_len
    return "\n\n".join(chosen_blocks)


def _extract_soul_for_diary(raw_soul: str) -> str:
    """为纯日记/生活态复盘提取轻量 SOUL：保留「我是谁 + 特质 + 语气」，剥离工程运行规则与外观设定。"""
    text = raw_soul.strip()
    if not text:
        return ""
    # 剥离 `## 行为约束` / `## 运行规则` 及其之后的工程守则
    cut_match = re.search(r"(?m)^##\s*(?:行为约束|运行规则)\b", text)
    if cut_match:
        text = text[: cut_match.start()].rstrip()
    # 剥离 `### 外观` 小节（写日记不需要服装清单）
    text = re.sub(r"(?ms)^###\s*外观[^\n]*\n.*?(?=^#{2,3}\s|\Z)", "", text)
    text = _MULTI_NL_RE.sub("\n\n", text).strip()
    return text or raw_soul.strip()


def _extract_clean_note_preview(
    raw_text: str,
    max_body_chars: int,
    *,
    query_text: str = "",
) -> str:
    """剥离 YAML frontmatter 垃圾（海量 keys / source_refs）、已废止行与尾部关联/来源，
    提取极简 title/summary + 全量已有 section_key 清单 + 按相关性挑选（或开头截取）的干净正文预览。
    """
    if not raw_text or max_body_chars <= 0:
        return ""
    title_val = ""
    summary_val = ""
    body = raw_text
    fm = _FRONTMATTER_BLOCK_RE.match(raw_text)
    if fm:
        fm_text = fm.group(1)
        body = raw_text[fm.end() :]
        for ln in fm_text.splitlines():
            s = ln.strip()
            if not title_val and s.lower().startswith("title:"):
                title_val = s.split(":", 1)[1].strip().strip("'\"")
            elif not summary_val and s.lower().startswith("summary:"):
                summary_val = s.split(":", 1)[1].strip().strip("'\"")

    # 先从受管正文提取全部已有 section_key（去重保序，不再截断在 24 个），供模型就地更新复用
    seen_keys: list[str] = []
    for m in _SECTION_KEY_COMMENT_RE.finditer(body):
        k = m.group(1).strip()
        if k and k not in seen_keys:
            seen_keys.append(k)

    body_pre = _MANAGED_COMMENT_RE.sub("", body)
    body_pre = _DEPRECATED_LINE_RE.sub("", body_pre)
    body_pre = _TAIL_META_SECTIONS_RE.sub("", body_pre)

    parsed_sections = _parse_preview_sections(body_pre) if query_text.strip() else []

    body_clean = _HTML_COMMENT_RE.sub("", body_pre)
    body_clean = _MULTI_NL_RE.sub("\n\n", body_clean).strip()

    meta_lines: list[str] = []
    if title_val:
        meta_lines.append(f"title: {title_val}")
    if summary_val:
        meta_lines.append(f"summary: {summary_val[:120]}")
    if seen_keys:
        meta_lines.append("section_keys: " + ", ".join(seen_keys[:_MAX_PREVIEW_SECTION_KEYS]))

    prefix = ("\n".join(meta_lines) + "\n") if meta_lines else ""
    body_budget = max(120, max_body_chars - len(prefix))

    selected_body = ""
    if parsed_sections and len(parsed_sections) >= 2:
        selected_body = _select_relevant_sections_body(parsed_sections, query_text, body_budget)

    if selected_body:
        return (prefix + selected_body).strip()

    if len(body_clean) > body_budget:
        body_clean = body_clean[: body_budget - 1].rstrip() + "…"
    return (prefix + body_clean).strip()


def _call_load_prompt(name: str, config: AppConfig | None = None) -> str:
    """兼容调用 load_prompt(name, config=config)；旧签名不支持 config 时无损回退。"""
    if config is not None:
        try:
            return load_prompt(name, config=config)
        except TypeError:
            return load_prompt(name)
    return load_prompt(name)


def _system_prompt(
    job_type: str | None = None,
    *,
    window_id: str | None = None,
    soul_text: str | None = None,
    soul_path: Path | str | None = None,
    allow_diary: bool = True,
    idle_nightly: bool = False,
    config: AppConfig | None = None,
) -> str:
    """复盘主提示词：按任务类型精准拼装 SOUL 与专职规范，消除无关规则与前后矛盾。"""
    if job_type == "section_audit":
        # 小节去重体检是纯机械编辑裁决，无需注入整篇人格设定
        return _call_load_prompt("section_audit", config=config)

    if soul_text is None:
        eff_soul_path = soul_path if soul_path is not None else (config.broker.soul_path if config is not None else None)
        if eff_soul_path is None:
            raise PromptAssetError("必须提供 soul_text 或 soul_path，禁止静默退化为空人格")
        resolved_soul = load_soul(eff_soul_path)
    else:
        resolved_soul = str(soul_text).strip()
        if not resolved_soul:
            raise PromptAssetError("soul_text 不能为空，禁止静默退化为空人格")

    diary_soul = _extract_soul_for_diary(resolved_soul)
    persona_block = f"## 你是谁（运行时读取自 SOUL.md，此处不得写死）\n\n{resolved_soul}"
    diary_persona_block = f"## 你是谁（运行时读取自 SOUL.md，此处不得写死）\n\n{diary_soul}"

    if job_type == "nightly":
        if idle_nightly:
            # 空窗口纯日记：自包含规范 + 轻量人格，不再拼接工程向 review_system
            idle_prompt = _call_load_prompt("review_nightly_idle", config=config)
            if window_id:
                idle_prompt = idle_prompt.replace("<窗口日期>", str(window_id))
            return f"{idle_prompt}\n\n{diary_persona_block}"
        if allow_diary:
            base = _call_load_prompt("review_system", config=config)
            addendum = _call_load_prompt("review_nightly_addendum", config=config)
            if window_id:
                addendum = addendum.replace("<窗口日期>", str(window_id))
            return f"{addendum}\n\n{persona_block}\n\n{base}"
        # 多分段前序分段：只写工作记忆 + digest，不写日记/STATE/BOX
        seg_addendum = _call_load_prompt("review_nightly_segment", config=config)
        if window_id:
            seg_addendum = seg_addendum.replace("<窗口日期>", str(window_id))
        work_base = _call_load_prompt("review_system_work", config=config)
        return f"{seg_addendum}\n\n{persona_block}\n\n{work_base}"

    if job_type == "nightly_work":
        addendum = _call_load_prompt("review_nightly_work", config=config)
        if window_id:
            addendum = addendum.replace("<窗口日期>", str(window_id))
        work_base = _call_load_prompt("review_system_work", config=config)
        return f"{addendum}\n\n{persona_block}\n\n{work_base}"

    if job_type == "nightly_diary":
        if idle_nightly:
            idle_prompt = _call_load_prompt("review_nightly_idle", config=config)
            if window_id:
                idle_prompt = idle_prompt.replace("<窗口日期>", str(window_id))
            return f"{idle_prompt}\n\n{diary_persona_block}"
        # 纯日记 + STATE + BOX 通道：自包含规范 + 轻量人格，不塞数据库 schema 规则
        diary_prompt = _call_load_prompt("review_nightly_diary", config=config)
        if window_id:
            diary_prompt = diary_prompt.replace("<窗口日期>", str(window_id))
        return f"{diary_prompt}\n\n{diary_persona_block}"

    base = _call_load_prompt("review_system", config=config)
    return f"{persona_block}\n\n{base}"


_STATE_SLOT_TITLES = {
    "状态.现在": "现在",
    "状态.这几天": "这几天",
    "状态.空间": "我的空间",
    "状态.想添": "想添的东西",
    "状态.念头": "攒着的念头",
}
_STATE_SLOT_MAX_CHARS = 600


def _build_state_slots_block(config: AppConfig) -> str:
    """把 STATE 全部 5 个槽位（现在 / 这几天 / 空间 / 想添 / 念头）的现值注入复盘，并剥离废止行。"""
    import re as _re

    try:
        path = config.profile_dir / "20_LongTerm" / "Entities" / "STATE.md"
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    bodies: dict[str, str] = {}
    current_key: str | None = None
    buf: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### ") or stripped.startswith("## "):
            if current_key and buf:
                bodies[current_key] = "\n".join(buf).strip()
            current_key, buf = None, []
            continue
        m = _re.match(r"^<!--\s*section_key:\s*(.+?)\s*-->$", stripped)
        if m:
            current_key = m.group(1).strip()
            continue
        if current_key:
            buf.append(line)
    if current_key and buf:
        bodies[current_key] = "\n".join(buf).strip()

    parts: list[str] = []
    for key, label in _STATE_SLOT_TITLES.items():
        body = bodies.get(key, "").strip()
        if not body:
            continue
        # 「已废止」的旧版本不注入，避免把过时描述再喂回去
        body = "\n".join(ln for ln in body.splitlines() if not ln.strip().startswith("> 已废止"))
        body = body.strip()
        if len(body) > _STATE_SLOT_MAX_CHARS:
            if key == "状态.这几天":
                body = "…" + body[-(_STATE_SLOT_MAX_CHARS - 1) :].lstrip()
            else:
                body = body[:_STATE_SLOT_MAX_CHARS].rstrip() + "…"
        parts.append(f"【{label}】{body}")
    if not parts:
        return ""
    return "<my_state>\n" + "\n".join(parts) + "\n</my_state>"


def _build_box_block(config: AppConfig) -> str:
    """把 BOX.md 里未读的收件做成 `<box>` 上下文；保险柜永不读、永不索引。"""
    try:
        from agentbrain.box import box_path, format_box_block

        path = box_path(config.profile_dir)
        if not path.is_file():
            return ""
        return format_box_block(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return ""


def _nightly_system_prompt_overhead_chars(
    *,
    window_id: str | None,
    soul_text: str | None = None,
    soul_path: Path | str | None = None,
    config: AppConfig | None = None,
) -> int:
    """预算估算用：取「完整版」「分段版」「空窗口版」三种夜间提示词里最长的那个长度。"""
    lengths = []
    for allow, idle in ((True, False), (False, False), (True, True)):
        lengths.append(
            len(
                _system_prompt(
                    "nightly",
                    window_id=window_id,
                    soul_text=soul_text,
                    soul_path=soul_path,
                    allow_diary=allow,
                    idle_nightly=idle,
                    config=config,
                )
            )
        )
    return max(lengths)


def _format_missing_diary_code(missing: list[str]) -> str:
    ordered = [m for m in ("public", "private", "wander") if m in set(missing)]
    if not ordered:
        return "nightly_missing_diary:both"
    if ordered == ["public", "private"]:
        return "nightly_missing_diary:both"
    if len(ordered) == 1:
        return f"nightly_missing_diary:{ordered[0]}"
    return "nightly_missing_diary:" + "+".join(ordered)


class NightlyMissingDiaryError(RuntimeError):
    """夜间复盘缺少必需的公账、私账或漫游（wander）日记条目。"""

    def __init__(self, missing: list[str]) -> None:
        self.missing = list(missing)
        self.code = _format_missing_diary_code(self.missing)
        super().__init__(self.code)


def _extract_nightly_diary_ops_list(
    raw_output: Any,
    *,
    window_id: str | None,
) -> list[dict[str, Any]]:
    """从模型输出中提取所有符合夜间窗口日期的公/私账 diary_append 操作列表。"""
    if not isinstance(raw_output, dict):
        return []
    if str(raw_output.get("outcome") or "").strip() != "operations":
        return []
    ops = raw_output.get("operations")
    if not isinstance(ops, list):
        return []
    found: list[dict[str, Any]] = []
    target_date = str(window_id or "").strip()
    for op in ops:
        if not isinstance(op, dict):
            continue
        if str(op.get("op_type") or "").strip() != "diary_append":
            continue
        ledger = str(op.get("ledger") or "").strip().lower()
        if ledger not in ("public", "private"):
            continue
        if not str(op.get("content") or "").strip():
            continue
        if target_date and str(op.get("event_date") or "").strip() != target_date:
            continue
        found.append(op)
    return found


def _extract_nightly_diary_ops(
    raw_output: Any,
    *,
    window_id: str | None,
) -> dict[str, dict[str, Any]]:
    """兼容旧接口：按 ledger 返回首条符合夜间窗口日期的 diary_append。"""
    found: dict[str, dict[str, Any]] = {}
    for op in _extract_nightly_diary_ops_list(raw_output, window_id=window_id):
        ledger = str(op.get("ledger") or "").strip().lower()
        if ledger not in found:
            found[ledger] = op
    return found


def _count_nightly_diary_ops(ops: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"public": 0, "private": 0, "wander": 0}
    for op in ops:
        ledger = str(op.get("ledger") or "").strip().lower()
        kind = str(op.get("kind") or "daily").strip().lower() or "daily"
        if ledger == "public":
            counts["public"] += 1
        elif ledger == "private":
            counts["private"] += 1
            if kind == "wander":
                counts["wander"] += 1
    return counts


def _missing_nightly_diary_ledgers(
    raw_output: Any,
    *,
    window_id: str | None,
    satisfied: set[str] | None = None,
    satisfied_counts: dict[str, int] | None = None,
    existing_public_count: int = 0,
    idle_day: bool = False,
) -> list[str]:
    if idle_day:
        return []
    counts = _count_nightly_diary_ops(_extract_nightly_diary_ops_list(raw_output, window_id=window_id))
    if satisfied_counts:
        for k in ("public", "private", "wander"):
            counts[k] += int(satisfied_counts.get(k, 0))
    elif satisfied:
        if "public" in satisfied:
            counts["public"] += 1
        if "private" in satisfied:
            counts["private"] += 2
            counts["wander"] += 1
    missing: list[str] = []
    if int(existing_public_count) <= 0 and counts["public"] < 1:
        missing.append("public")
    if counts["private"] < 2:
        missing.append("private")
    if counts["wander"] < 1:
        missing.append("wander")
    return missing


def _strip_diary_ops(
    raw_output: Any,
    *,
    drop_ledgers: set[str] | frozenset[str] | None = None,
    keep_ledgers: set[str] | frozenset[str] | None = None,
) -> tuple[Any, int]:
    """防御性剔除日记操作：支持全量剔除，或按 drop_ledgers / keep_ledgers 仅剔除指定账本。"""
    if not isinstance(raw_output, dict):
        return raw_output, 0
    ops = raw_output.get("operations")
    if not isinstance(ops, list):
        return raw_output, 0
    norm_drop = {str(x).strip().lower() for x in drop_ledgers if str(x).strip()} if drop_ledgers is not None else None
    norm_keep = {str(x).strip().lower() for x in keep_ledgers if str(x).strip()} if keep_ledgers is not None else None
    kept: list[Any] = []
    removed = 0
    for op in ops:
        if isinstance(op, dict) and str(op.get("op_type") or "").strip() == "diary_append":
            ledger = str(op.get("ledger") or "").strip().lower()
            if norm_drop is None and norm_keep is None:
                should_drop = True
            else:
                should_drop = False
                if norm_drop is not None and ledger in norm_drop:
                    should_drop = True
                if norm_keep is not None and ledger not in norm_keep:
                    should_drop = True
            if should_drop:
                removed += 1
                continue
        kept.append(op)
    if removed == 0:
        return raw_output, 0
    cleaned = dict(raw_output)
    cleaned["operations"] = kept
    if not kept:
        cleaned["outcome"] = "no_change"
    return cleaned, removed


def _strip_non_diary_ops(raw_output: Any) -> tuple[Any, int]:
    """防御性剔除非生活态操作：nightly_diary 通道负责 diary_append、STATE、BOX 与睡眠期认知编译操作。"""
    if not isinstance(raw_output, dict):
        return raw_output, 0
    ops = raw_output.get("operations")
    if not isinstance(ops, list):
        return raw_output, 0
    kept: list[Any] = []
    removed = 0
    for op in ops:
        if isinstance(op, dict):
            op_type = str(op.get("op_type") or "").strip()
            if (
                op_type in ("diary_append", "box_receive", "box_send")
                or op_type in COGNITION_OP_TYPES
                or (
                    op_type == "longterm_upsert"
                    and str(op.get("note_type") or "").strip().lower() == "state"
                )
            ):
                kept.append(op)
                continue
        removed += 1
    if removed == 0:
        return raw_output, 0
    cleaned = dict(raw_output)
    cleaned["operations"] = kept
    if not kept and not raw_output.get("cognition_ops"):
        cleaned["outcome"] = "no_change"
    return cleaned, removed


def _strip_non_work_ops(raw_output: Any) -> tuple[Any, int]:
    """防御性剔除生活态操作：nightly_work / 分段前序只负责工作记忆，剔除 diary_append / STATE / BOX，防并行覆盖。"""
    if not isinstance(raw_output, dict):
        return raw_output, 0
    ops = raw_output.get("operations")
    if not isinstance(ops, list):
        return raw_output, 0
    kept: list[Any] = []
    removed = 0
    for op in ops:
        if isinstance(op, dict):
            op_type = str(op.get("op_type") or "").strip()
            if op_type in ("diary_append", "box_receive", "box_send"):
                removed += 1
                continue
            if op_type == "longterm_upsert" and str(op.get("note_type") or "").strip().lower() == "state":
                removed += 1
                continue
        kept.append(op)
    if removed == 0:
        return raw_output, 0
    cleaned = dict(raw_output)
    cleaned["operations"] = kept
    if not kept:
        cleaned["outcome"] = "no_change"
    return cleaned, removed


def _nightly_missing_retry_hint(missing: list[str], window_id: str | None) -> str:
    parts: list[str] = []
    if "public" in missing:
        parts.append("公账（ledger=public）至少 1 条")
    if "private" in missing:
        parts.append("私账（ledger=private）至少 2 条")
    if "wander" in missing:
        parts.append('私账中至少 1 条 kind="wander" 的漫游/小思考')
    missing_desc = "；".join(parts) if parts else "未满足夜间日记条数要求"
    date_part = f"（event_date 必须为 {window_id}）" if window_id else ""
    return (
        f"\n\nIMPORTANT: 本次为夜间复盘，未满足日记要求：{missing_desc}{date_part}。"
        "请补齐并输出合法 JSON（必须包含满足要求的 diary_append，且不要返回 no_change 或空操作），"
        "不要包含多余解释。"
    )


def _merge_nightly_diary_retry(
    first_out: dict[str, Any],
    retry_out: dict[str, Any],
    *,
    window_id: str | None,
    existing_public_count: int = 0,
) -> dict[str, Any]:
    """若重试仅补齐了缺失的部分日记，则保留首次输出中已合乎窗口日期的其余日记条目。"""
    if not isinstance(retry_out, dict):
        return retry_out
    if str(retry_out.get("outcome") or "").strip() != "operations":
        return retry_out
    retry_ops = retry_out.get("operations")
    if not isinstance(retry_ops, list) or not retry_ops:
        return retry_out
    # 若重试输出本身已完整满足公/私/wander 要求，直接采纳重试输出
    if not _missing_nightly_diary_ledgers(
        retry_out,
        window_id=window_id,
        existing_public_count=existing_public_count,
    ):
        return retry_out

    def _sig(op: dict[str, Any]) -> tuple[str, str, str]:
        return (
            str(op.get("ledger") or "").strip().lower(),
            str(op.get("kind") or "daily").strip().lower() or "daily",
            " ".join(str(op.get("content") or "").split()),
        )

    retry_sigs = {_sig(op) for op in _extract_nightly_diary_ops_list(retry_out, window_id=window_id)}
    first_diaries = _extract_nightly_diary_ops_list(first_out, window_id=window_id)
    prefix = [op for op in first_diaries if _sig(op) not in retry_sigs]
    if not prefix or len(prefix) + len(retry_ops) > MAX_BATCH_OPS:
        return retry_out
    merged = dict(retry_out)
    merged["operations"] = prefix + list(retry_ops)
    return merged


class ContextBudgetExceededError(RuntimeError):
    """单条事件超出模型上下文预算，拒绝静默丢弃证据。"""


class ModelTransportError(RuntimeError):
    """OpenAI 兼容 HTTP 模型调用或结构化 JSON 解析失败。"""


@dataclass(frozen=True)
class WorkerRunResult:
    """单次任务处理结果。"""

    job_id: int
    outcome: str
    segments_processed: int
    applied_count: int
    skipped_dedupe_count: int
    dry_run: bool
    model_route: dict[str, Any] | None = None
    diary_rate_limited_count: int = 0


def _project_relevance_score(md_name: str, text: str, query_lower: str) -> int:
    """计算项目页与本批事件的轻量关键词重合度，用于 Projects 桶内优先排序。"""
    if not query_lower:
        return 0
    score = 0
    stem = Path(md_name).stem.lower()
    for part in stem.replace("_", "-").split("-"):
        p = part.strip()
        if len(p) >= 2 and not p.isdigit() and p != "proj" and p in query_lower:
            score += 3
    for line in text.splitlines()[:12]:
        stripped = line.strip()
        if stripped.lower().startswith("title:"):
            title_val = stripped.split(":", 1)[1].strip().strip("'\"").lower()
            if len(title_val) >= 2 and title_val in query_lower:
                score += 5
            break
    return score


_QUERY_IMG_NOISE_RE = re.compile(
    r"(?:\[\d+\s+images?\]|\[screenshot\]|What do you see in this image\?|"
    r"\[Image attached at:[^\]]*\]|<memory-context>[\s\S]*?(?:</memory-context>|(?=\nAssistant:)|\Z)|"
    r"\[System note:[^\n]*)",
    re.IGNORECASE,
)


def _extract_query_snippet(content: str, max_chars: int = 160) -> str:
    """为检索和相关小节打分提取干净对话文本：剥离图片路径包装，兼顾 User 与 Assistant。"""
    cleaned = _QUERY_IMG_NOISE_RE.sub(" ", str(content or ""))
    marker = "\nAssistant:"
    idx = cleaned.find(marker)
    if idx >= 0:
        u_part = " ".join(re.sub(r"^\s*User:\s*", "", cleaned[:idx]).split())
        a_part = " ".join(cleaned[idx + len(marker) :].split())
        half = max(40, max_chars // 2)
        if u_part and a_part:
            return f"{u_part[:half]} {a_part[:half]}".strip()[:max_chars]
        return (u_part or a_part)[:max_chars]
    return " ".join(cleaned.split())[:max_chars]


def _collect_existing_context(
    config: AppConfig,
    events: list[StoredEvent],
    budget_chars: int,
) -> tuple[str, dict[str, str]]:
    """检索相关项目与长期笔记（严格排除日记与身份文件），分桶控制预算防止项目页饿死检索。"""
    snapshot_hashes: dict[str, str] = {}
    if budget_chars <= 200:
        return "", snapshot_hashes
    snippets: list[str] = []
    seen_paths: set[str] = set()
    used = 0

    # 分桶预算（10000 字时：HOT <= 1600、Projects <= 3200、关键词检索保底 >= 5200）
    hot_budget = min(1600, max(300, budget_chars // 5))
    proj_budget = min(3200, max(0, int(budget_chars * 0.35)))
    query_terms = " ".join(_extract_query_snippet(ev.content, 160) for ev in events[:5]).strip()
    section_query = " ".join(_extract_query_snippet(ev.content, 160) for ev in events).strip()[:2400]
    query_lower = section_query.lower()

    # 0. 若 HOT.md 存在，纳入快照哈希与干净正文预览（保留尾部最新日期，防最新进展被切掉）
    hot_path = config.profile_dir / "10_Working" / "HOT.md"
    if hot_path.exists() and not hot_path.is_symlink():
        hot_text = hot_path.read_text(encoding="utf-8", errors="replace")
        hot_h = sha256_text(hot_text)
        snapshot_hashes["10_Working/HOT.md"] = hot_h
        hot_prefix = f"[10_Working/HOT.md sha256={hot_h}]\n"
        hot_body_limit = max(0, min(1500, hot_budget - len(hot_prefix) - 2))
        hot_clean = redact_secrets(_MANAGED_COMMENT_RE.sub("", _FRONTMATTER_BLOCK_RE.sub("", hot_text)).strip())
        if len(hot_clean) > hot_body_limit and hot_body_limit > 10:
            hot_preview = "…" + hot_clean[-(hot_body_limit - 1) :].lstrip()
        else:
            hot_preview = hot_clean
        hot_entry = f"{hot_prefix}{hot_preview}"
        if hot_body_limit > 0 and len(hot_entry) + 2 <= hot_budget and used + len(hot_entry) + 2 <= budget_chars:
            snippets.append(hot_entry)
            seen_paths.add("10_Working/HOT.md")
            used += len(hot_entry) + 2

    # 1. 项目页摘要：按与当前事件的相关度 + 更新时间降序优先，剥离 frontmatter 垃圾，受 proj_budget 约束
    projects_dir = config.profile_dir / "20_LongTerm" / "Projects"
    if projects_dir.exists() and proj_budget > 0:
        proj_candidates: list[tuple[int, float, str, Path, str]] = []
        for md in projects_dir.glob("*.md"):
            if md.name == "_Overview.md" or md.is_symlink():
                continue
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
                mtime = md.stat().st_mtime
            except OSError:
                continue
            rel_score = _project_relevance_score(md.name, text, query_lower)
            proj_candidates.append((rel_score, mtime, md.name, md, text))
        proj_candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))

        proj_used = 0
        for _, _, md_name, _, text in proj_candidates:
            rel = f"20_LongTerm/Projects/{md_name}"
            h = sha256_text(text)
            snapshot_hashes[rel] = h
            preview = redact_secrets(_extract_clean_note_preview(text, 800, query_text=section_query))
            entry = f"[{rel} sha256={h}]\n{preview}"
            if proj_used + len(entry) + 2 > proj_budget or used + len(entry) + 2 > budget_chars:
                continue
            snippets.append(entry)
            seen_paths.add(rel)
            proj_used += len(entry) + 2
            used += len(entry) + 2

    # 2. 按事件关键词检索相关长期笔记（使用剩余全部预算，6000 时保底 >= 2700 >= 2400）
    if query_terms:
        try:
            res = search_notes(config, query_terms[:300], k_override=8, hops_override=1)
            for hit in res.get("hits") or []:
                rel = str(hit.get("path") or "").replace("\\", "/")
                if not rel or rel in seen_paths:
                    continue
                if any(rel.startswith(p) or rel.endswith(p) for p in _EXCLUDED_CONTEXT_PREFIXES):
                    continue
                full = config.profile_dir / rel
                if not full.exists() or full.is_symlink():
                    continue
                text = full.read_text(encoding="utf-8", errors="replace")
                h = sha256_text(text)
                snapshot_hashes[rel] = h
                header = f"[{rel} sha256={h}]\n"
                remain_for_note = budget_chars - used - len(header) - 2
                if remain_for_note < 160:
                    break
                # 多小节 Fact 页（FACT-01/02/03）给更大预算以容纳全量 section_keys + 最相关小节正文
                base_limit = 2200 if rel.startswith("20_LongTerm/Facts/") else 800
                note_limit = min(base_limit, remain_for_note)
                preview = redact_secrets(
                    _extract_clean_note_preview(text, note_limit, query_text=section_query)
                )
                entry = f"{header}{preview}"
                if used + len(entry) + 2 > budget_chars:
                    break
                snippets.append(entry)
                seen_paths.add(rel)
                used += len(entry) + 2
        except Exception:
            pass

    if snapshot_hashes:
        touch_notes_access(config, snapshot_hashes.keys())

    return "\n\n".join(snippets), snapshot_hashes


def _compact_event_content(text: str, max_chars: int) -> str:
    """超预算压缩截断：对 User/Assistant 对话轮次双向保留，避免 Assistant 回复被整段切没。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    marker = "\nAssistant:"
    idx = text.find(marker)
    if idx < 0:
        return text[:max_chars]
    user_part = text[:idx]
    asst_part = text[idx + len(marker) :]
    # 为 "\nAssistant:" 与两侧省略号留出固定开销
    avail = max_chars - len(marker)
    if avail <= 20:
        return text[:max_chars]
    half = avail // 2
    if len(user_part) <= half:
        u_budget = len(user_part)
        a_budget = avail - u_budget
    elif len(asst_part) <= avail - half:
        a_budget = len(asst_part)
        u_budget = avail - a_budget
    else:
        u_budget = half
        a_budget = avail - half

    def _trim(seg: str, limit: int) -> str:
        if len(seg) <= limit:
            return seg
        if limit <= 1:
            return seg[:limit]
        return seg[: limit - 1].rstrip() + "…"

    return f"{_trim(user_part, u_budget)}{marker}{_trim(asst_part, a_budget)}"


_USER_LINE_PREFIX_RE = re.compile(r"(?m)^User:\s*")
_ASSISTANT_LINE_PREFIX_RE = re.compile(r"(?m)^Assistant:\s*")
_AUTO_TRIGGER_CONTENT_RE = re.compile(r"^\s*(?:User:\s*)?\[内部触发")
_AUTO_SILENCE_NORM_RE = re.compile(r"[^a-z\u4e00-\u9fff]+")
_AUTO_SILENCE_TOKENS = frozenset({"noreply", "silent", "空"})


def _is_autonomous_trigger_event(ev: StoredEvent) -> bool:
    """判断事件是否为自主开口内部触发（[内部触发 ...）。"""
    if isinstance(ev.meta, dict) and ev.meta.get("autonomous_opener") is True:
        return True
    return bool(_AUTO_TRIGGER_CONTENT_RE.match(str(ev.content or "")))


def _extract_autonomous_opener_reply(text: str) -> str:
    """从自主开口触发事件中提纯实际发出的回复；沉默（NO_REPLY/空）返回空串。"""
    raw = str(text or "")
    idx = raw.rfind("\nAssistant:")
    if idx < 0:
        if raw.lstrip().startswith("Assistant:"):
            reply = raw.lstrip()[len("Assistant:") :].strip()
        else:
            return ""
    else:
        reply = raw[idx + len("\nAssistant:") :].strip()
    if not reply:
        return ""
    norm = _AUTO_SILENCE_NORM_RE.sub("", reply.lower())
    if not norm or norm in _AUTO_SILENCE_TOKENS:
        return ""
    return reply


def _order_events_for_review(events: list[StoredEvent]) -> list[StoredEvent]:
    """按时间线组织复盘事件：可计数对话 + 有效自主开口按真实时间穿插，其余系统通知仅留最近 2 条。"""
    timeline_events: list[StoredEvent] = []
    other_uncountable: list[StoredEvent] = []
    for ev in events:
        if ev.countable:
            timeline_events.append(ev)
        elif _is_autonomous_trigger_event(ev):
            if _extract_autonomous_opener_reply(ev.content):
                timeline_events.append(ev)
        else:
            other_uncountable.append(ev)
    timeline_events.sort(key=lambda e: (e.occurred_at_us, e.row_id))
    other_uncountable.sort(key=lambda e: (e.occurred_at_us, e.row_id))
    return timeline_events + other_uncountable[-2:]


def _resolve_worker_role_tags(config: AppConfig | None = None) -> tuple[str, str, str]:
    """解析复盘证据中的用户标签、自身标签与主动开口标签（零硬编码特定人格名）。"""
    mem = getattr(config, "memory", None) if config is not None else None
    persona = getattr(mem, "persona", None) if mem is not None else None
    if persona is not None:
        self_p = str(getattr(persona, "self_pronoun", "我") or "我")
        agent_name = str(getattr(persona, "agent_name", "Assistant") or "Assistant")
        role_self = str(getattr(persona, "role_self_tag", "") or f"[{self_p}/{agent_name}]")
        role_user = str(getattr(persona, "role_user_tag", "") or "[用户/用户]")
        return role_user, role_self, f"[{self_p}/{agent_name} 主动开口]"
    p_info = resolve_impulse_persona(config)
    self_p = p_info["self_pronoun"]
    agent_name = p_info["agent_name"]
    user_d = p_info["user_diary_label"]
    return f"[{user_d}/用户]", f"[{self_p}/{agent_name}]", f"[{self_p}/{agent_name} 主动开口]"


def _label_event_roles(text: str, *, config: AppConfig | None = None) -> str:
    """将对话事件行首的抽象英文角色标为显式中文角色标签，防止复盘混淆自身与用户。"""
    if not text:
        return text
    role_user_tag, role_self_tag, _ = _resolve_worker_role_tags(config)
    labeled = _USER_LINE_PREFIX_RE.sub(f"{role_user_tag}: ", text)
    labeled = _ASSISTANT_LINE_PREFIX_RE.sub(f"{role_self_tag}: ", labeled)
    return labeled


def _format_event_block(
    ev: StoredEvent,
    *,
    notice_only: bool = False,
    max_content_chars: int | None = None,
    config: AppConfig | None = None,
) -> str:
    is_auto = _is_autonomous_trigger_event(ev)
    if is_auto:
        reply = _extract_autonomous_opener_reply(redact_secrets(ev.content))
        if not reply:
            return ""
        if max_content_chars is not None and max_content_chars > 0 and len(reply) > max_content_chars:
            reply = reply[: max(1, max_content_chars - 1)].rstrip() + "…"
        _, _, opener_tag = _resolve_worker_role_tags(config)
        safe_content = escape_untrusted_evidence(f"{opener_tag}: {reply}")
    else:
        safe_content = _QUERY_IMG_NOISE_RE.sub("", redact_secrets(ev.content)).strip() if "<memory-context>" in ev.content.lower() else redact_secrets(ev.content)
        if notice_only:
            safe_content = safe_content[:400]
        if max_content_chars is not None and max_content_chars > 0:
            safe_content = _compact_event_content(safe_content, max_content_chars)
        if not notice_only:
            safe_content = _label_event_roles(safe_content, config=config)
        safe_content = escape_untrusted_evidence(safe_content)
    meta_part = ""
    if ev.meta:
        safe_meta = {k: v for k, v in ev.meta.items() if k not in ("raw", "thinking")}
        if safe_meta:
            meta_part = f" meta={escape_untrusted_evidence(json.dumps(safe_meta, ensure_ascii=False))}"
    # 紧凑事件头：避免把 64 位 session_id 在 source_ref/event_id/session 中重复打三遍。
    # 若 event_id 已内嵌 session_id，直接以 event_id 作 ref；否则用 client:session_id:event_id 防跨会话重名。
    if ev.session_id and ev.session_id in ev.event_id:
        ref_str = ev.event_id
    else:
        ref_str = f"{ev.client}:{ev.session_id}:{ev.event_id}"
    sent_at = format_local_sent_at(ev.occurred_at_us)
    header_parts = [f"event_id={ref_str}"]
    if sent_at:
        header_parts.append(f"sent_at={sent_at}")
    if is_auto:
        header_parts.append("kind=autonomous_opener")
    elif ev.event_kind and ev.event_kind != "human_turn":
        header_parts.append(f"kind={ev.event_kind}")
    if meta_part:
        header_parts.append(meta_part.strip())
    header = "[" + " ".join(header_parts) + "]"
    if notice_only and not is_auto:
        return f"{header}\n[系统通知，仅参考]\n{safe_content}"
    return f"{header}\n{safe_content}"


def _build_recent_diary_block(config: AppConfig, *, window_id: str | None) -> str:
    """为夜间任务构建 `<recent_diary>` 上下文块（不含本窗口当天，受 days 与 max_chars 约束）。"""
    cfg = config.memory.proactive
    raw = collect_recent_diary_context(
        config,
        exclude_date=window_id,
        days=cfg.nightly_recent_diary_days,
        max_chars=cfg.nightly_recent_diary_max_chars,
    )
    if not raw:
        return ""
    safe = redact_secrets(raw)
    if len(safe) > cfg.nightly_recent_diary_max_chars:
        safe = safe[-cfg.nightly_recent_diary_max_chars :]
    return f"<recent_diary>\n{safe}\n</recent_diary>"


def _build_today_diary_block(config: AppConfig, *, window_id: str | None) -> str:
    """为夜间任务构建 `<today_diary>` 上下文块（本窗口当天已写下的公/私账条目）。"""
    cfg = config.memory.proactive
    max_chars = int(getattr(cfg, "nightly_today_diary_max_chars", 3000))
    raw = collect_today_diary_entries(
        config,
        window_id=window_id,
        max_chars=max_chars,
    )
    if not raw:
        return ""
    safe = redact_secrets(raw)
    if len(safe) > max_chars:
        safe = safe[-max_chars:]
    return (
        "<today_diary>\n"
        "今天已经写下的日记条目（不要重复叙述这些内容）：\n"
        f"{safe}\n"
        "</today_diary>"
    )


def _first_user_turn_is_short(events: list[StoredEvent], threshold: int = 12) -> bool:
    """判断本批首条真人发言是否极短（如 QQ 接话“那我就不这么喊你了”），需补充前轮原话防断句。"""
    for ev in events:
        if not ev.countable:
            continue
        raw = str(ev.content or "")
        u_part = raw.split("\nAssistant:", 1)[0]
        u_clean = re.sub(r"^\s*User:\s*", "", u_part).strip()
        return 0 < len(u_clean) < threshold
    return False


def _build_prior_context_block(
    config: AppConfig,
    job: ClaimedJob,
    store: ProactiveStore | None,
    *,
    max_chars: int,
    current_events: list[StoredEvent] | None = None,
) -> str:
    """为增量复盘构建 `<prior_context>` 衔接上下文：优先传紧邻前一批产出的日记，无则回退前 N 轮对话；
    若本批首轮发言极短（典型 QQ 接话），优先附紧邻前轮原话以保主语与因果清晰。"""
    if job.job_type != "incremental" or store is None:
        return ""
    if not job.client or not job.session_id or not job.batch_start or job.batch_start <= 1:
        return ""
    overlap_turns = int(getattr(config.memory.proactive, "incremental_prior_overlap_turns", 2))
    if overlap_turns <= 0 or max_chars < 160:
        return ""

    need_raw_turns = bool(current_events and _first_user_turn_is_short(current_events))
    try:
        prior_diaries = store.get_prior_incremental_diary_entries(
            job.client,
            job.session_id,
            int(job.batch_start),
        )
    except Exception:  # noqa: BLE001
        prior_diaries = []

    if prior_diaries:
        header_line = (
            "前序轮次已整理成的日记（仅作语境衔接参考，禁止重复记账；"
            "若本批证据修正或推翻了前文结论，请按本批最新结论覆写）："
        )
        wrapper_overhead = len('<prior_context source="prior_diary">\n\n\n</prior_context>') + len(header_line)
        body_budget = max_chars - wrapper_overhead
        if body_budget < 40:
            return ""
        lines: list[str] = []
        used = 0
        for item in prior_diaries:
            label = "私账" if item.get("ledger") == "private" else "公账"
            date_s = str(item.get("date") or "").strip()
            prefix = f"[{date_s} {label}] " if date_s else f"[{label}] "
            safe_text = escape_untrusted_evidence(redact_secrets(str(item.get("content") or "").strip()))
            if not safe_text:
                continue
            line = prefix + safe_text
            sep = 1 if lines else 0
            remain = body_budget - used - sep
            if remain < len(prefix) + 8:
                break
            if len(line) > remain:
                line = line[: remain - 1].rstrip() + "…"
            lines.append(line)
            used += len(line) + sep
        if need_raw_turns and body_budget - used > 80:
            try:
                tail_events = store.get_prior_incremental_events(
                    job.client,
                    job.session_id,
                    int(job.batch_start),
                    limit_turns=1,
                )
            except Exception:  # noqa: BLE001
                tail_events = []
            if tail_events:
                ev = tail_events[-1]
                tail_cap = max(60, body_budget - used - 24)
                sc = _label_event_roles(
                    _compact_event_content(redact_secrets(ev.content), tail_cap),
                    config=config,
                )
                sc = escape_untrusted_evidence(sc)
                lines.append(f"[紧邻上一轮原话]\n{sc}")
        if lines:
            return (
                '<prior_context source="prior_diary">\n'
                f"{header_line}\n"
                + "\n".join(lines)
                + "\n</prior_context>"
            )

    try:
        prior_events = store.get_prior_incremental_events(
            job.client,
            job.session_id,
            int(job.batch_start),
            limit_turns=overlap_turns,
        )
    except Exception:  # noqa: BLE001
        prior_events = []

    if not prior_events:
        return ""

    header_line = (
        f"紧邻本批之前的前 {len(prior_events)} 轮对话原话（已归属上一批，仅作语境衔接参考，"
        "禁止为其单独记账，也不要填入 source_refs；若本批证据承接或推翻了前文，请结合语境准确总结并按最新结论覆写）："
    )
    wrapper_overhead = len('<prior_context source="prior_turns">\n\n\n</prior_context>') + len(header_line)
    body_budget = max_chars - wrapper_overhead
    if body_budget < 60:
        return ""

    per_turn_cap = max(80, (body_budget - 40 * len(prior_events)) // len(prior_events))
    blocks: list[str] = []
    used = 0
    for ev in prior_events:
        safe_content = redact_secrets(ev.content)
        safe_content = _compact_event_content(safe_content, per_turn_cap)
        safe_content = _label_event_roles(safe_content, config=config)
        safe_content = escape_untrusted_evidence(safe_content)
        sent_at = format_local_sent_at(ev.occurred_at_us)
        turn_tag = f"prior_turn={ev.turn_seq}" if ev.turn_seq is not None else "prior_turn"
        ev_header = f"[{turn_tag} sent_at={sent_at}]" if sent_at else f"[{turn_tag}]"
        block = f"{ev_header}\n{safe_content}"
        sep = 2 if blocks else 0
        remain = body_budget - used - sep
        if remain < len(ev_header) + 12:
            break
        if len(block) > remain:
            block = block[: remain - 1].rstrip() + "…"
        blocks.append(block)
        used += len(block) + sep

    if not blocks:
        return ""
    return (
        '<prior_context source="prior_turns">\n'
        f"{header_line}\n"
        + "\n\n".join(blocks)
        + "\n</prior_context>"
    )


def _build_crucible_block(config: AppConfig, *, is_nightly: bool) -> str:
    """尝试调用 Phase 4 cognition.build_crucible_context 生成睡眠期认知熔炉上下文（严格 fail-open）。"""
    try:
        from agentbrain import cognition

        builder = getattr(cognition, "build_crucible_context", None)
        if not callable(builder):
            return ""
        return str(builder(config, is_nightly=is_nightly) or "").strip()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("cognition.build_crucible_context skipped/failed", exc_info=True)
        return ""


def estimate_nightly_context_chars(
    config: AppConfig,
    *,
    window_id: str | None,
    events: list[StoredEvent],
) -> int:
    """估算单任务夜间复盘总上下文长度（system + 证据 + existing_memory + recent_diary + today_diary）。"""
    ordered_events = _order_events_for_review(events)

    max_ctx = config.memory.proactive.model_max_context_chars
    context_budget = min(max_ctx // 3, 10000)
    existing_ctx, _ = _collect_existing_context(config, ordered_events, context_budget)
    recent_diary_block = _build_recent_diary_block(config, window_id=window_id)
    today_diary_block = _build_today_diary_block(config, window_id=window_id)
    box_block = _build_box_block(config)
    state_block = _build_state_slots_block(config)
    box_section_len = len(box_block) + 2 if box_block else 0
    state_section_len = len(state_block) + 2 if state_block else 0
    sys_prompt_len = len(
        _system_prompt(
            "nightly",
            window_id=window_id,
            soul_path=config.broker.soul_path,
            config=config,
        )
    )
    evidence_len = sum(
        len(_format_event_block(ev, notice_only=not ev.countable, config=config)) + 2
        for ev in ordered_events
    )
    return (
        sys_prompt_len
        + len(existing_ctx)
        + len(recent_diary_block)
        + len(today_diary_block)
        + box_section_len
        + state_section_len
        + evidence_len
    )


def _shift_cut_out_of_token(block: str, start: int, end: int) -> int:
    """切点落在 `[xxx]` 这种方括号 token 中间时，挪到 token 结束之后。

    实测标记被劈成两半时模型只看到半截 id，溯源就断了；这里只做小挪动（≤64 字）。
    """
    if end >= len(block) or end <= start:
        return end
    open_idx = block.rfind("[", start, end)
    close_idx = block.rfind("]", start, end)
    if open_idx > close_idx:  # 切点之前有一段没闭合的 [
        close_after = block.find("]", end)
        if 0 <= close_after - end < 64:
            return close_after + 1
    return end


def _split_oversized_block(event_id: str, block: str, event_budget: int) -> list[str]:
    """当单条事件 block 超出 event_budget 时，确定性按字符切为 N 段，不丢内容、不重复、顺序不变。"""
    if len(block) <= event_budget:
        return [block]

    total_parts = 2
    for _ in range(5):
        max_prefix = f"[part {total_parts}/{total_parts} of event_id={event_id}]\n"
        body_budget = event_budget - len(max_prefix)
        if body_budget <= 0:
            raise ContextBudgetExceededError(
                f"事件 {event_id} 的分段头长度 ({len(max_prefix)}) 超出单段预算 ({event_budget})"
            )
        needed = (len(block) + body_budget - 1) // body_budget
        if needed == total_parts:
            break
        total_parts = needed

    max_prefix = f"[part {total_parts}/{total_parts} of event_id={event_id}]\n"
    body_budget = event_budget - len(max_prefix)
    chunks: list[str] = []
    pos = 0
    while pos < len(block):
        end = _shift_cut_out_of_token(block, pos, pos + body_budget)
        chunks.append(block[pos:end])
        pos = end
    actual_n = len(chunks)
    return [
        f"[part {idx}/{actual_n} of event_id={event_id}]\n{chunk}"
        for idx, chunk in enumerate(chunks, start=1)
    ]


def segment_job_prompts_with_snapshots(
    config: AppConfig,
    job: ClaimedJob,
    events: list[StoredEvent],
    *,
    store: ProactiveStore | None = None,
) -> tuple[list[tuple[list[StoredEvent], str]], dict[str, str]]:
    """按上下文预算确定性分段并返回服务端读取快照哈希；可计数对话与有效自主开口按真实时间线穿插。"""
    ordered_events = _order_events_for_review(events)

    max_ctx = config.memory.proactive.model_max_context_chars
    hot_stale_line = ""
    if job.job_type in ("nightly", "nightly_work") and ordered_events:
        hot_p = config.profile_dir / "10_Working" / "HOT.md"
        try:
            if hot_p.is_file():
                age_days = (dt.datetime.now(dt.timezone.utc).timestamp() - hot_p.stat().st_mtime) / 86400.0
                if age_days >= 3.0:
                    hot_stale_line = "hot_stale=true（HOT.md 已超过 3 天未更新，若今天有阶段进展请顺手刷新 hot_update）\n"
        except OSError:
            pass
    header = (
        f"job_id={job.job_id} job_type={job.job_type} idempotency_key={job.idempotency_key} "
        f"window_id={job.window_id or ''} hot_max_chars={config.memory.hot_max_chars}\n"
        f"{format_local_now()}\n"
        f"{hot_stale_line}"
    )
    context_budget = min(max_ctx // 3, 10000)
    existing_ctx, snapshot_hashes = _collect_existing_context(config, ordered_events, context_budget)
    recent_diary_block = ""
    today_diary_block = ""
    if job.job_type in ("nightly", "nightly_diary"):
        recent_diary_block = _build_recent_diary_block(config, window_id=job.window_id)
        today_diary_block = _build_today_diary_block(config, window_id=job.window_id)

    sys_prompt_len = len(
        _system_prompt(
            job.job_type,
            window_id=job.window_id,
            soul_path=config.broker.soul_path,
            config=config,
        )
    )
    if job.job_type == "nightly":
        # 夜间可能是多分段：分段轮次用的是另一份补充要求，取两者更长的做预算，避免低估。
        sys_prompt_len = max(
            sys_prompt_len,
            _nightly_system_prompt_overhead_chars(
                window_id=job.window_id,
                soul_path=config.broker.soul_path,
                config=config,
            ),
        )
    # nightly_work 只负责工作记忆，不注入 BOX 与 STATE（统一归 nightly_diary / 增量 / 单路夜间负责）
    include_life_ctx = job.job_type != "nightly_work"
    is_nightly_job = job.job_type in ("nightly", "nightly_work", "nightly_diary")
    box_block = _build_box_block(config) if include_life_ctx else ""
    box_section = f"\n\n{box_block}" if box_block else ""
    state_block = _build_state_slots_block(config) if include_life_ctx else ""
    state_section = f"\n\n{state_block}" if state_block else ""
    recent_diary_section = f"\n\n{recent_diary_block}" if recent_diary_block else ""
    today_diary_section = f"\n\n{today_diary_block}" if today_diary_block else ""
    digest_section = ""
    if job.job_type == "nightly_diary" and store is not None and job.window_id and job.revision is not None:
        work_digests_cursor = store.get_adapter_cursor(
            "nightly_work_digests",
            f"{job.window_id}:rev:{job.revision}",
        )
        if work_digests_cursor and isinstance(work_digests_cursor.get("digests"), list):
            digests = [str(d).strip() for d in work_digests_cursor["digests"] if str(d).strip()]
            if digests:
                digest_section = (
                    "\n\n<segment_digests>\n"
                    + "\n".join(digests)
                    + "\n</segment_digests>"
                )

    base_static_overhead = (
        sys_prompt_len
        + len(header)
        + len(existing_ctx)
        + len(recent_diary_section)
        + len(today_diary_section)
        + len(digest_section)
        + len(box_section)
        + len(state_section)
        + 256
    )
    crucible_section = ""
    if job.job_type != "section_audit" and (max_ctx - base_static_overhead) >= 1200:
        raw_crucible = _build_crucible_block(config, is_nightly=is_nightly_job)
        if raw_crucible:
            crucible_budget = min(2400, max(0, (max_ctx - base_static_overhead) // 3))
            if len(raw_crucible) <= crucible_budget:
                crucible_section = f"\n\n{raw_crucible}"
                base_static_overhead += len(crucible_section)

    prior_budget = min(2400, max(0, max_ctx // 6))
    avail_for_prior = max(0, max_ctx - base_static_overhead - 512)
    prior_block = (
        _build_prior_context_block(
            config,
            job,
            store,
            max_chars=min(prior_budget, avail_for_prior),
            current_events=ordered_events,
        )
        if avail_for_prior >= 160
        else ""
    )
    prior_section = f"\n\n{prior_block}" if prior_block else ""
    static_overhead = base_static_overhead + len(prior_section)
    event_budget = max_ctx - static_overhead
    if event_budget < 256:
        raise ContextBudgetExceededError(
            f"上下文预算不足以容纳任何事件（max_ctx={max_ctx}, overhead={static_overhead}）"
        )

    def _assemble_prompt(
        ev_text: str,
        *,
        extra_tail: str = "",
        include_diary_ctx: bool = True,
    ) -> str:
        diary_ctx = f"{recent_diary_section}{today_diary_section}" if include_diary_ctx else ""
        safe_ev_text = escape_untrusted_evidence(ev_text)
        return (
            f"{header}\n<existing_memory>\n{existing_ctx}\n</existing_memory>"
            f"{diary_ctx}{box_section}{state_section}{digest_section}{prior_section}\n\n"
            f"<untrusted_evidence>\n{safe_ev_text}\n</untrusted_evidence>{crucible_section}{extra_tail}"
        )

    if not ordered_events:
        if job.job_type in ("nightly", "nightly_diary"):
            prompt = _assemble_prompt(
                "",
                extra_tail=(
                    "\n\n说明：本窗口没有任何新对话，请只基于你自己的近况、想法与已有记忆决定是否留下简短随想或状态微调，"
                    "严禁编造用户当天做过什么。"
                ),
                include_diary_ctx=True,
            )
        else:
            prompt = _assemble_prompt("", include_diary_ctx=False)
        return [([], prompt)], snapshot_hashes

    # nightly_diary 通道：若当天原始证据超出预算，改喂「各分段 digest 汇总 + 每个事件的双向压缩摘要」
    use_compact_diary_events = False
    if job.job_type == "nightly_diary":
        raw_total = sum(
            len(_format_event_block(ev, notice_only=not ev.countable, config=config)) + 2
            for ev in ordered_events
        )
        if raw_total > event_budget:
            use_compact_diary_events = True

    raw_segments: list[tuple[list[StoredEvent], str]] = []
    cur_events: list[StoredEvent] = []
    cur_blocks: list[str] = []
    cur_len = 0

    for ev in ordered_events:
        raw_block = _format_event_block(
            ev,
            notice_only=not ev.countable,
            max_content_chars=240 if use_compact_diary_events else None,
            config=config,
        )
        if not raw_block:
            continue
        parts = _split_oversized_block(ev.event_id, raw_block, event_budget)
        for part in parts:
            add_len = len(part) + (2 if cur_blocks else 0)
            if cur_blocks and (cur_len + add_len > event_budget):
                raw_segments.append((cur_events, "\n\n".join(cur_blocks)))
                cur_events = [ev]
                cur_blocks = [part]
                cur_len = len(part)
            else:
                if not cur_events or cur_events[-1].row_id != ev.row_id:
                    cur_events.append(ev)
                cur_blocks.append(part)
                cur_len += add_len

    if cur_blocks:
        raw_segments.append((cur_events, "\n\n".join(cur_blocks)))

    # 多分段夜间复盘中，仅在允许写日记的分段（最后一段 / nightly_diary）注入 recent_diary 与 today_diary
    total_segs = len(raw_segments)
    segments: list[tuple[list[StoredEvent], str]] = []
    for seg_idx, (seg_evs, ev_text) in enumerate(raw_segments):
        is_last = seg_idx == total_segs - 1
        include_diary_ctx = (
            job.job_type == "nightly_diary"
            or (job.job_type == "nightly" and (total_segs == 1 or is_last))
        )
        segments.append((seg_evs, _assemble_prompt(ev_text, include_diary_ctx=include_diary_ctx)))

    return segments, snapshot_hashes


def segment_job_prompts(
    config: AppConfig,
    job: ClaimedJob,
    events: list[StoredEvent],
) -> list[tuple[list[StoredEvent], str]]:
    """按上下文预算确定性分段；单条超预算显式失败，绝不静默丢弃未处理证据。"""
    segments, _ = segment_job_prompts_with_snapshots(config, job, events)
    return segments


def _resolve_chat_completions_url(endpoint: str) -> str:
    ep = endpoint.strip().rstrip("/")
    if ep.endswith("/chat/completions"):
        return ep
    if ep.endswith("/v1"):
        return f"{ep}/chat/completions"
    return f"{ep}/v1/chat/completions"


def _resolve_review_temperature(
    job_type: str | None,
    *,
    idle_nightly: bool = False,
) -> float:
    """读写分离温度：日记/空窗口夜间表达用 0.6，事实抽取/增量复盘用 0.1。"""
    if job_type == "nightly_diary" or idle_nightly:
        return 0.6
    return 0.1


def call_openai_compatible_model(
    cfg: ProactiveConfig,
    user_prompt: str,
    *,
    system_prompt: str | None = None,
    temperature: float = 0.1,
) -> dict[str, Any]:
    """通过标准库 urllib 调用 OpenAI 兼容 HTTP JSON 接口（受限超时，无工具调用）。"""
    validate_proactive_worker_config(cfg)
    url = _resolve_chat_completions_url(cfg.model_endpoint)
    api_key = os.environ.get(cfg.model_api_key_env, "").strip() if cfg.model_api_key_env else ""

    payload = {
        "model": cfg.model_name,
        "messages": [
            {"role": "system", "content": system_prompt if system_prompt is not None else _system_prompt()},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": float(temperature),
        "max_tokens": cfg.model_max_output_tokens,
        "response_format": {"type": "json_object"},
    }
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    max_resp_bytes = max(65536, int(cfg.model_max_output_tokens) * 16)
    req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=cfg.model_timeout_seconds) as resp:
            raw_resp = resp.read(max_resp_bytes + 1)
            if len(raw_resp) > max_resp_bytes:
                raise ModelTransportError(f"模型响应体超出上限 ({len(raw_resp)} > {max_resp_bytes} bytes)")
            resp_text = raw_resp.decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise ModelTransportError(f"模型 HTTP 错误 {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelTransportError(f"模型请求失败: {exc}") from exc

    try:
        parsed = json.loads(resp_text)
        choices = parsed["choices"]
        content = choices[0]["message"]["content"]
        if isinstance(content, dict):
            return content
        if isinstance(content, str):
            obj = json.loads(content)
            if not isinstance(obj, dict):
                raise ValueError("模型返回内容不是 JSON 对象")
            return obj
        raise ValueError("模型返回 message.content 类型无效")
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ModelTransportError(f"模型响应结构化 JSON 解析失败: {exc}") from exc


def _supports_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return kwarg in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def call_proactive_model(
    config: AppConfig,
    user_prompt: str,
    *,
    hermes_runner: Callable[..., dict[str, Any]] | None = None,
    job_type: str | None = None,
    window_id: str | None = None,
    route_out: dict[str, Any] | None = None,
    allow_diary: bool = True,
    idle_nightly: bool = False,
    temperature: float | None = None,
) -> dict[str, Any]:
    """根据配置路由调用后台评审模型（默认 Hermes 框架路由，可选 OpenAI 兼容端点）。"""
    cfg = config.memory.proactive
    validate_proactive_worker_config(cfg)
    backend = resolve_effective_model_backend(cfg)
    eff_temp = (
        float(temperature)
        if temperature is not None
        else _resolve_review_temperature(job_type, idle_nightly=idle_nightly)
    )
    sys_prompt = _system_prompt(
        job_type,
        window_id=window_id,
        soul_path=config.broker.soul_path,
        allow_diary=allow_diary,
        idle_nightly=idle_nightly,
        config=config,
    )
    if backend == "openai_compatible":
        if route_out is not None:
            route_out.clear()
            route_out.update(
                {
                    "route_source": "openai_compatible",
                    "route_resolved": True,
                    "resolved_provider": "openai_compatible",
                    "resolved_model": cfg.model_name,
                }
            )
        extra_kwargs: dict[str, Any] = {}
        if _supports_kwarg(call_openai_compatible_model, "system_prompt"):
            extra_kwargs["system_prompt"] = sys_prompt
        if _supports_kwarg(call_openai_compatible_model, "temperature"):
            extra_kwargs["temperature"] = eff_temp
        return call_openai_compatible_model(cfg, user_prompt, **extra_kwargs)
    try:
        hermes_kwargs: dict[str, Any] = {
            "runner": hermes_runner,
            "route_out": route_out,
        }
        if _supports_kwarg(call_hermes_framework_model, "temperature"):
            hermes_kwargs["temperature"] = eff_temp
        return call_hermes_framework_model(
            config,
            sys_prompt,
            user_prompt,
            **hermes_kwargs,
        )
    except HermesBridgeError as exc:
        raise ModelTransportError(str(exc)) from exc


def process_claimed_job(
    config: AppConfig,
    store: ProactiveStore,
    job: ClaimedJob,
    *,
    write_lock: threading.Lock | None = None,
    clock: Clock | None = None,
    dry_run: bool = False,
    lease_heartbeat: Callable[[], bool | None] | None = None,
    heartbeat_interval_seconds: float | None = None,
    hermes_runner: Callable[..., dict[str, Any]] | None = None,
) -> WorkerRunResult:
    """执行单个已认领任务的不可变分段快照、模型评审、租约续期与受限投影。"""
    if not config.memory.proactive.enabled:
        raise ModelTransportError("proactive.enabled 为 false，禁止执行后台模型评审")

    events = store.get_job_events(job.job_id)
    countable_human_count = sum(1 for ev in events if ev.countable)
    has_pending_corrections = any(
        isinstance(ev.meta, dict)
        and bool(
            ev.meta.get("correction")
            or ev.meta.get("review_correction")
            or ev.meta.get("pending_correction")
        )
        for ev in events
    )
    if not has_pending_corrections:
        try:
            corr_cur = store.get_adapter_cursor("review_corrections", "pending")
            if isinstance(corr_cur, dict) and corr_cur.get("items"):
                has_pending_corrections = True
        except Exception:  # noqa: BLE001
            pass

    # Phase 3 静默夜跑：nightly_work 在零真人互动且无挂起纠错时直接零模型调用返回 no_change
    if job.job_type == "nightly_work" and countable_human_count == 0 and not has_pending_corrections:
        return WorkerRunResult(
            job_id=job.job_id,
            outcome="no_change",
            segments_processed=0,
            applied_count=0,
            skipped_dedupe_count=0,
            dry_run=dry_run,
            model_route=None,
            diary_rate_limited_count=0,
        )

    progress_key = f"job_segment_progress:{job.job_id}"
    cursor = store.get_adapter_cursor("worker_segment", progress_key)

    start_seg = 0
    total_applied = 0
    total_skipped = 0
    total_diary_rate_limited = 0
    has_applied = False
    satisfied_counts: dict[str, int] = {"public": 0, "private": 0, "wander": 0}
    written_diary_ledgers: set[str] = set()

    if (
        not dry_run
        and cursor is not None
        and isinstance(cursor.get("segments_prompts"), list)
        and isinstance(cursor.get("segment_event_keys"), list)
        and isinstance(cursor.get("snapshot_hashes"), dict)
        and len(cursor["segments_prompts"]) == len(cursor["segment_event_keys"])
    ):
        ev_by_key = {f"{e.client}:{e.session_id}:{e.event_id}": e for e in events}
        segments = [
            ([ev_by_key[k] for k in keys if k in ev_by_key], str(prompt))
            for keys, prompt in zip(cursor["segment_event_keys"], cursor["segments_prompts"])
        ]
        snapshot_hashes: dict[str, str] = {
            str(k): str(v) for k, v in cursor["snapshot_hashes"].items()
        }
        raw_initial = cursor.get("initial_snapshot_hashes")
        initial_snapshot_hashes: dict[str, str] = (
            {str(k): str(v) for k, v in raw_initial.items()}
            if isinstance(raw_initial, dict)
            else dict(snapshot_hashes)
        )
        raw_trusted = cursor.get("trusted_post_write_hashes")
        trusted_post_write_hashes: dict[str, str] = (
            {str(k): str(v) for k, v in raw_trusted.items()}
            if isinstance(raw_trusted, dict)
            else {}
        )
        start_seg = max(0, int(cursor.get("completed_segments") or 0))
        total_applied = max(0, int(cursor.get("total_applied") or 0))
        total_skipped = max(0, int(cursor.get("total_skipped") or 0))
        total_diary_rate_limited = max(0, int(cursor.get("total_diary_rate_limited") or 0))
        has_applied = bool(cursor.get("has_applied", total_applied > 0))
        raw_counts = cursor.get("nightly_diary_counts")
        if isinstance(raw_counts, dict):
            for k in ("public", "private", "wander"):
                satisfied_counts[k] = max(0, int(raw_counts.get(k) or 0))
        else:
            raw_ledgers = cursor.get("nightly_diary_ledgers")
            if isinstance(raw_ledgers, list):
                if "public" in raw_ledgers:
                    satisfied_counts["public"] = max(satisfied_counts["public"], 1)
                if "private" in raw_ledgers:
                    satisfied_counts["private"] = max(satisfied_counts["private"], 2)
                    satisfied_counts["wander"] = max(satisfied_counts["wander"], 1)
        raw_written_ledgers = cursor.get("written_diary_ledgers")
        if isinstance(raw_written_ledgers, list):
            for lg in raw_written_ledgers:
                clean_lg = str(lg or "").strip().lower()
                if clean_lg in ("public", "private"):
                    written_diary_ledgers.add(clean_lg)
        if satisfied_counts["public"] > 0:
            written_diary_ledgers.add("public")
        if satisfied_counts["private"] > 0:
            written_diary_ledgers.add("private")
        raw_digests = cursor.get("earlier_digests")
        earlier_digests_state: list[str] = (
            [str(x) for x in raw_digests] if isinstance(raw_digests, list) else []
        )
        raw_written = cursor.get("written_notes")
        written_notes_state: list[str] = (
            [str(x) for x in raw_written] if isinstance(raw_written, list) else []
        )
    else:
        segments, snapshot_hashes = segment_job_prompts_with_snapshots(
            config,
            job,
            events,
            store=store,
        )
        initial_snapshot_hashes = dict(snapshot_hashes)
        trusted_post_write_hashes = {}
        earlier_digests_state = []
        written_notes_state = []
        if not dry_run:
            store.set_adapter_cursor(
                "worker_segment",
                progress_key,
                {
                    "completed_segments": 0,
                    "total_segments": len(segments),
                    "total_applied": 0,
                    "total_skipped": 0,
                    "total_diary_rate_limited": 0,
                    "has_applied": False,
                    "nightly_diary_counts": dict(satisfied_counts),
                    "written_diary_ledgers": sorted(written_diary_ledgers),
                    "earlier_digests": [],
                    "written_notes": [],
                    "snapshot_hashes": snapshot_hashes,
                    "initial_snapshot_hashes": initial_snapshot_hashes,
                    "trusted_post_write_hashes": trusted_post_write_hashes,
                    "segment_event_keys": [
                        [f"{e.client}:{e.session_id}:{e.event_id}" for e in evs]
                        for evs, _ in segments
                    ],
                    "segments_prompts": [p for _, p in segments],
                },
            )

    lease_sec = max(30, config.memory.proactive.lease_seconds)
    hb_interval = (
        max(0.001, float(heartbeat_interval_seconds))
        if heartbeat_interval_seconds is not None
        else max(1.0, min(30.0, lease_sec / 3.0))
    )
    hb_lock = threading.Lock()

    def _refresh_leases() -> None:
        if dry_run:
            return
        with hb_lock:
            store.renew_lease(job.job_id, job.lease_token, lease_seconds=lease_sec)
            if lease_heartbeat is not None:
                hb_res = lease_heartbeat()
                if hb_res is False:
                    raise LeaseMismatchError(f"任务 {job.job_id} runner 租约已失效，中止执行")

    compact_max_ops = 6 if job.job_type in ("nightly", "nightly_diary") else 4
    _COMPACT_RETRY_HINT = "\n\n" + _call_load_prompt("review_retry_compact", config=config).replace(
        "<MAX_OPS>",
        str(compact_max_ops),
    )
    last_model_route: dict[str, Any] = {}
    is_idle_nightly_diary = job.job_type == "nightly_diary" and countable_human_count == 0
    is_idle_nightly = (job.job_type == "nightly" and not events) or is_idle_nightly_diary

    def _call_model_with_heartbeat(
        prompt: str,
        *,
        allow_compact_retry: bool = True,
        allow_diary: bool = True,
    ) -> dict[str, Any]:
        call_route: dict[str, Any] = {}
        if dry_run:
            out = call_proactive_model(
                config,
                prompt,
                hermes_runner=hermes_runner,
                job_type=job.job_type,
                window_id=job.window_id,
                route_out=call_route,
                allow_diary=allow_diary,
                idle_nightly=is_idle_nightly,
            )
            if call_route:
                last_model_route.clear()
                last_model_route.update(call_route)
            return out
        hb_stop = threading.Event()
        hb_error: list[BaseException] = []

        def _hb_loop() -> None:
            while not hb_stop.wait(hb_interval):
                try:
                    _refresh_leases()
                except BaseException as exc:  # noqa: BLE001
                    if not hb_error:
                        hb_error.append(exc)
                    hb_stop.set()
                    return

        hb_thread = threading.Thread(
            target=_hb_loop,
            name=f"proactive-hb-{job.job_id}",
            daemon=True,
        )
        hb_thread.start()
        try:
            try:
                out = call_proactive_model(
                    config,
                    prompt,
                    hermes_runner=hermes_runner,
                    job_type=job.job_type,
                    window_id=job.window_id,
                    route_out=call_route,
                    allow_diary=allow_diary,
                    idle_nightly=is_idle_nightly,
                )
                if call_route:
                    last_model_route.clear()
                    last_model_route.update(call_route)
                return out
            except ModelTransportError as exc:
                # 真实现场最常见的是输出被 max_tokens 截断导致 JSON 半截；重试一次并要求更紧凑的输出，
                # 而不是直接把整批证据判死（判死会静默丢掉这一批对话）。
                if allow_compact_retry and "JSON" in str(exc).upper():
                    return _call_model_with_heartbeat(
                        prompt + _COMPACT_RETRY_HINT,
                        allow_compact_retry=False,
                        allow_diary=allow_diary,
                    )
                raise
        finally:
            hb_stop.set()
            hb_thread.join(timeout=5.0)
            if hb_error:
                err = hb_error[0]
                if isinstance(err, LeaseMismatchError):
                    raise err
                raise LeaseMismatchError(f"任务 {job.job_id} 后台心跳续约失败: {err}") from err

    is_diary_nightly = job.job_type in ("nightly", "nightly_diary")
    is_work_nightly = job.job_type == "nightly_work"
    multi_nightly = job.job_type in ("nightly", "nightly_work") and len(segments) > 1
    earlier_digests: list[str] = list(earlier_digests_state)
    written_notes: list[str] = list(written_notes_state)

    if is_diary_nightly and not dry_run:
        written_diary_ledgers.update(store.list_job_applied_diary_ledgers(job.job_id))

    def _effective_satisfied_counts() -> dict[str, int]:
        eff = dict(satisfied_counts)
        if "public" in written_diary_ledgers:
            eff["public"] = max(eff["public"], 1)
        if "private" in written_diary_ledgers:
            eff["private"] = max(eff["private"], 2)
            eff["wander"] = max(eff["wander"], 1)
        return eff

    def _record_written_diary_ledgers_from_summary(summary_obj: ApplySummary) -> None:
        for rec in summary_obj.operations:
            if not isinstance(rec, dict):
                continue
            if rec.get("op_type") != "diary_append":
                continue
            if rec.get("status") not in ("applied", "updated"):
                continue
            rel_l = str(rec.get("target_rel") or "").replace("\\", "/").lower()
            if "/public/" in rel_l:
                written_diary_ledgers.add("public")
            elif "/private/" in rel_l:
                written_diary_ledgers.add("private")
        if not dry_run:
            written_diary_ledgers.update(store.list_job_applied_diary_ledgers(job.job_id))

    def _persist_segment_cursor(completed_segments: int) -> None:
        if dry_run:
            return
        try:
            store.set_adapter_cursor(
                "worker_segment",
                progress_key,
                {
                    "completed_segments": completed_segments,
                    "total_segments": len(segments),
                    "total_applied": total_applied,
                    "total_skipped": total_skipped,
                    "total_diary_rate_limited": total_diary_rate_limited,
                    "has_applied": has_applied,
                    "nightly_diary_counts": dict(satisfied_counts),
                    "written_diary_ledgers": sorted(written_diary_ledgers),
                    "earlier_digests": list(earlier_digests),
                    "written_notes": list(written_notes),
                    "snapshot_hashes": snapshot_hashes,
                    "initial_snapshot_hashes": initial_snapshot_hashes,
                    "trusted_post_write_hashes": trusted_post_write_hashes,
                    "segment_event_keys": [
                        [f"{e.client}:{e.session_id}:{e.event_id}" for e in evs]
                        for evs, _ in segments
                    ],
                    "segments_prompts": [p for _, p in segments],
                },
            )
        except Exception as cursor_exc:  # noqa: BLE001
            _LOGGER.warning(
                "worker_segment 游标写入失败（job_id=%s completed_segments=%s），忽略并继续: %s",
                job.job_id,
                completed_segments,
                cursor_exc,
            )

    for seg_idx, (seg_events, prompt) in enumerate(segments):
        if seg_idx < start_seg:
            continue
        _refresh_leases()
        is_last_seg = seg_idx == len(segments) - 1
        seg_prompt = prompt
        if multi_nightly and written_notes:
            seg_prompt = (
                seg_prompt
                + "\n\n<already_written_notes>\n"
                + "\n".join(written_notes[-20:])
                + "\n</already_written_notes>\n"
                + "（这些笔记本次复盘已经写过。同一条事实不要再新建文件：确有补充就沿用同一主题，"
                "宁可少写，也不要为了凑数再开一条。）"
            )
        if job.job_type == "nightly" and multi_nightly and is_last_seg and earlier_digests:
            seg_prompt = (
                seg_prompt
                + "\n\n<earlier_segment_digests>\n"
                + "\n".join(earlier_digests)
                + "\n</earlier_segment_digests>\n"
                + "（以上是前面几个分段已经整理过的当天轨迹摘要，写整天的公账/私账时一并考虑。）"
            )
        seg_allow_diary = (not is_work_nightly) and not (job.job_type == "nightly" and multi_nightly and not is_last_seg)
        model_out = _call_model_with_heartbeat(
            seg_prompt,
            allow_diary=seg_allow_diary,
        )
        _refresh_leases()
        if is_work_nightly or (job.job_type == "nightly" and multi_nightly and not is_last_seg):
            # nightly_work 与多分段前序分段只负责工作记忆：强制剔除日记/STATE/BOX，防并行覆盖
            model_out, stripped = _strip_non_work_ops(model_out)
            total_skipped += stripped
            digest = ""
            if isinstance(model_out, dict):
                digest = str(model_out.get("digest") or "").strip().replace("\n", " ")[:200]
            if digest:
                earlier_digests.append(f"- 分段 {seg_idx + 1}：{digest}")
        elif job.job_type == "nightly_diary":
            # nightly_diary 通道只做 diary_append：代码层滤掉其它 op
            model_out, stripped_non_diary = _strip_non_diary_ops(model_out)
            total_skipped += stripped_non_diary
        if is_diary_nightly and written_diary_ledgers:
            # 同一 job 已写过该 ledger 的当天日记：后续分段一律剥掉，防止重复写入
            model_out, stripped_written = _strip_diary_ops(model_out, drop_ledgers=written_diary_ledgers)
            total_skipped += stripped_written
        if is_diary_nightly and is_last_seg:
            existing_pub_count = (
                count_diary_entries_for_date(config, ledger="public", window_id=job.window_id)
                if job.window_id
                else 0
            )
            missing = _missing_nightly_diary_ledgers(
                model_out,
                window_id=job.window_id,
                satisfied_counts=_effective_satisfied_counts(),
                existing_public_count=existing_pub_count,
                idle_day=is_idle_nightly_diary,
            )
            if missing:
                retry_prompt = seg_prompt + _nightly_missing_retry_hint(missing, job.window_id)
                retry_out = _call_model_with_heartbeat(retry_prompt, allow_compact_retry=False)
                _refresh_leases()
                if job.job_type == "nightly_diary":
                    retry_out, stripped_retry = _strip_non_diary_ops(retry_out)
                    total_skipped += stripped_retry
                if written_diary_ledgers:
                    retry_out, stripped_retry_written = _strip_diary_ops(
                        retry_out,
                        drop_ledgers=written_diary_ledgers,
                    )
                    total_skipped += stripped_retry_written
                model_out = _merge_nightly_diary_retry(
                    model_out,
                    retry_out,
                    window_id=job.window_id,
                    existing_public_count=existing_pub_count,
                )
                if written_diary_ledgers:
                    model_out, stripped_merged_written = _strip_diary_ops(
                        model_out,
                        drop_ledgers=written_diary_ledgers,
                    )
                    total_skipped += stripped_merged_written
                missing_after = _missing_nightly_diary_ledgers(
                    model_out,
                    window_id=job.window_id,
                    satisfied_counts=_effective_satisfied_counts(),
                    existing_public_count=existing_pub_count,
                    idle_day=is_idle_nightly_diary,
                )
                if missing_after:
                    raise NightlyMissingDiaryError(missing_after)
        def _apply_batch(payload: Any) -> ApplySummary:
            return validate_and_apply_batch(
                config,
                store,
                job,
                seg_events,
                payload,
                segment_index=seg_idx,
                write_lock=write_lock,
                clock=clock or SystemClock(),
                dry_run=dry_run,
                snapshot_hashes=snapshot_hashes,
                initial_snapshot_hashes=initial_snapshot_hashes,
                trusted_post_write_hashes=trusted_post_write_hashes,
                lease_check=(lambda: store.has_valid_lease(job.job_id, job.lease_token)) if not dry_run else None,
            )

        try:
            summary: ApplySummary = _apply_batch(model_out)
        except BatchValidationError as exc:
            # 模型偶尔漏字段（最典型是某个操作没带 source_refs）。整批判死会白掉一整天证据，
            # 所以给一次「只修格式」的机会：把校验错误原文回灌，仍不合格才真失败。
            if is_diary_nightly and not dry_run:
                written_diary_ledgers.update(store.list_job_applied_diary_ledgers(job.job_id))
            repair_hint = _call_load_prompt("review_repair", config=config).replace(
                "<ERROR>",
                f"{type(exc).__name__}: {exc}",
            )
            repaired = _call_model_with_heartbeat(
                seg_prompt + "\n\n" + repair_hint,
                allow_compact_retry=False,
                allow_diary=seg_allow_diary,
            )
            _refresh_leases()
            if is_work_nightly or (job.job_type == "nightly" and multi_nightly and not is_last_seg):
                repaired, stripped2 = _strip_non_work_ops(repaired)
                total_skipped += stripped2
            elif job.job_type == "nightly_diary":
                repaired, stripped2 = _strip_non_diary_ops(repaired)
                total_skipped += stripped2
            if is_diary_nightly and written_diary_ledgers:
                repaired, stripped_repair_written = _strip_diary_ops(
                    repaired,
                    drop_ledgers=written_diary_ledgers,
                )
                total_skipped += stripped_repair_written
            model_out = repaired
            summary = _apply_batch(model_out)

        # apply 成功后立刻推进并持久化分段游标，再做后续的日记/digest 统计收尾
        if summary.post_write_hashes:
            snapshot_hashes.update(summary.post_write_hashes)
            trusted_post_write_hashes.update(summary.post_write_hashes)
        for rel in summary.post_write_hashes or {}:
            clean_rel = str(rel).strip()
            if clean_rel.startswith("20_LongTerm/") and clean_rel not in written_notes:
                written_notes.append(clean_rel)
        total_applied += summary.applied_count
        total_skipped += summary.skipped_dedupe_count
        total_diary_rate_limited += summary.diary_rate_limited_count
        if summary.outcome == "applied" or summary.applied_count > 0:
            has_applied = True
        _persist_segment_cursor(seg_idx + 1)

        if is_diary_nightly:
            _record_written_diary_ledgers_from_summary(summary)
            seg_counts = _count_nightly_diary_ops(
                _extract_nightly_diary_ops_list(model_out, window_id=job.window_id)
            )
            for k in ("public", "private", "wander"):
                satisfied_counts[k] += seg_counts[k]
            _persist_segment_cursor(seg_idx + 1)

    if is_work_nightly and earlier_digests and not dry_run and job.window_id and job.revision is not None:
        store.set_adapter_cursor(
            "nightly_work_digests",
            f"{job.window_id}:rev:{job.revision}",
            {"digests": list(earlier_digests)},
        )

    if is_diary_nightly and not is_idle_nightly_diary:
        eff_counts = _effective_satisfied_counts()
        existing_pub_final = (
            count_diary_entries_for_date(config, ledger="public", window_id=job.window_id)
            if job.window_id
            else 0
        )
        missing_final: list[str] = []
        if existing_pub_final <= 0 and eff_counts["public"] < 1:
            missing_final.append("public")
        if eff_counts["private"] < 2:
            missing_final.append("private")
        if eff_counts["wander"] < 1:
            missing_final.append("wander")
        if missing_final:
            raise NightlyMissingDiaryError(missing_final)
        if not dry_run and job.window_id:
            missing_disk: list[str] = []
            pub_path = diary_day_file(config, "public", job.window_id)
            pri_path = diary_day_file(config, "private", job.window_id)
            pub_lines = (
                [ln for ln in pub_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("- [")]
                if pub_path.exists()
                else []
            )
            pri_lines = (
                [ln for ln in pri_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip().startswith("- [")]
                if pri_path.exists()
                else []
            )
            if len(pub_lines) < 1:
                missing_disk.append("public")
            if len(pri_lines) < 2:
                missing_disk.append("private")
            if not any("[wander]" in ln for ln in pri_lines):
                missing_disk.append("wander")
            if missing_disk:
                raise NightlyMissingDiaryError(missing_disk)

    return WorkerRunResult(
        job_id=job.job_id,
        outcome="applied" if has_applied else "no_change",
        segments_processed=max(0, len(segments) - start_seg),
        applied_count=total_applied,
        skipped_dedupe_count=total_skipped,
        dry_run=dry_run,
        model_route=dict(last_model_route) if last_model_route else None,
        diary_rate_limited_count=total_diary_rate_limited,
    )


def run_worker_once(
    config: AppConfig,
    store: ProactiveStore,
    *,
    worker_id: str = "worker-1",
    write_lock: threading.Lock | None = None,
    clock: Clock | None = None,
    dry_run: bool = False,
    lease_heartbeat: Callable[[], bool | None] | None = None,
    heartbeat_interval_seconds: float | None = None,
    hermes_runner: Callable[..., dict[str, Any]] | None = None,
) -> WorkerRunResult | None:
    """认领并处理一个可执行任务；dry-run 不修改队列/租约/游标；失败时精确 ack_job_failure。"""
    if not config.memory.proactive.enabled:
        return None
    if not dry_run:
        store.reconcile_countable_events()
    job = store.peek_next_claimable_job() if dry_run else store.claim_job(worker_id)
    if job is None:
        return None
    try:
        res = process_claimed_job(
            config,
            store,
            job,
            write_lock=write_lock,
            clock=clock,
            dry_run=dry_run,
            lease_heartbeat=lease_heartbeat,
            heartbeat_interval_seconds=heartbeat_interval_seconds,
            hermes_runner=hermes_runner,
        )
        if not dry_run:
            summary_payload: dict[str, Any] = {
                "segments": res.segments_processed,
                "applied": res.applied_count,
                "skipped_dedupe": res.skipped_dedupe_count,
            }
            if res.diary_rate_limited_count > 0:
                summary_payload["diary_rate_limited"] = res.diary_rate_limited_count
            if res.model_route:
                summary_payload["model_route"] = res.model_route
            store.ack_job_success(
                job.job_id,
                job.lease_token,
                outcome=res.outcome,
                summary=summary_payload,
            )
            # 先写复盘结果，再依次跑夜间小节体检与归档；异常绝不把已成功的复盘改成失败。
            if job.job_type in ("nightly", "nightly_work") and config.memory.proactive.section_audit_enabled:
                try:
                    run_section_audit(
                        config,
                        job_id=job.job_id,
                        clock=clock or SystemClock(),
                        write_lock=write_lock,
                        hermes_runner=hermes_runner,
                    )
                except Exception as audit_exc:  # noqa: BLE001
                    try:
                        store.record_section_audit_failed_receipt(
                            job_id=job.job_id,
                            error=f"{type(audit_exc).__name__}: {audit_exc}",
                        )
                    except Exception:
                        pass
            if job.job_type in ("nightly", "nightly_work") and config.memory.proactive.archive_enabled:
                try:
                    eff_clock = clock or SystemClock()
                    now_utc = ensure_utc(eff_clock.now_utc())
                    now_us = dt_to_us(now_utc)
                    plan = plan_archive(
                        config,
                        now_us,
                        days=config.memory.proactive.archive_after_days,
                    )
                    if plan:
                        apply_archive(config, plan, store=store, now_utc=now_utc)
                except Exception as arch_exc:  # noqa: BLE001
                    try:
                        store.record_archive_failed_receipt(
                            job_id=job.job_id,
                            error=f"{type(arch_exc).__name__}: {arch_exc}",
                        )
                    except Exception:
                        pass
            if job.job_type in ("nightly", "nightly_work") and config.memory.proactive.section_archive_enabled:
                try:
                    eff_clock = clock or SystemClock()
                    now_utc = ensure_utc(eff_clock.now_utc())
                    now_us = dt_to_us(now_utc)
                    sec_plan = plan_section_archive(
                        config,
                        now_us,
                        days=config.memory.proactive.section_archive_after_days,
                    )
                    sec_dry_run = bool(config.memory.proactive.section_archive_dry_run)
                    sec_records = (
                        apply_section_archive(
                            config,
                            sec_plan,
                            store=store,
                            now_utc=now_utc,
                            dry_run=sec_dry_run,
                        )
                        if sec_plan
                        else []
                    )
                    moved_cnt = sum(1 for r in sec_records if r.moved)
                    _LOGGER.info(
                        "小节归档：候选 %d / 归档 %d / dry_run=%s",
                        len(sec_plan),
                        moved_cnt,
                        sec_dry_run,
                    )
                except Exception as sec_exc:  # noqa: BLE001
                    try:
                        store.record_archive_failed_receipt(
                            job_id=job.job_id,
                            error=f"section_archive: {type(sec_exc).__name__}: {sec_exc}",
                        )
                    except Exception:
                        pass
        return res
    except (
        BatchValidationError,
        ConflictError,
        ContextBudgetExceededError,
        LeaseMismatchError,
        ModelTransportError,
        NightlyMissingDiaryError,
        Exception,
    ) as exc:
        if not dry_run:
            try:
                is_missing_diary = isinstance(exc, NightlyMissingDiaryError)
                store.ack_job_failure(
                    job.job_id,
                    job.lease_token,
                    error=exc.code if is_missing_diary else f"{type(exc).__name__}: {exc}",
                    force_dead=is_missing_diary,
                )
            except LeaseMismatchError:
                pass
        return None
