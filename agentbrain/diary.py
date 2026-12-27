"""公/私账日记追加与读取模块（支持 diary.gate 门控开关）。"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agentbrain.acl import display_client_id
from agentbrain.atomic import atomic_write_text
from agentbrain.config import AppConfig


class DiaryGateError(PermissionError):
    """日记门控开启时拒绝访问私账。"""


def _ledger_dir(config: AppConfig, ledger: str) -> Path:
    normalized = str(ledger or "").strip().lower()
    if normalized == "public":
        return config.profile_dir / "30_Diary" / "Public"
    if normalized == "private":
        return config.profile_dir / "30_Diary" / "Private"
    if normalized == "lifelog":
        return config.profile_dir / "30_Diary" / "LifeLog"
    raise ValueError(f"不支持的 ledger 类型: {ledger!r}（仅支持 public / private / lifelog）")


def diary_rel_path(config: AppConfig, ledger: str, date_str: str) -> str:
    """按 ``diary.layout`` 生成相对 profile 的日记路径（flat | year_month）。"""
    normalized = str(ledger or "").strip().lower()
    sub = "Public" if normalized == "public" else "Private"
    layout = str(getattr(config.memory, "diary_layout", "flat")).strip().lower()
    if layout == "year_month":
        year, month = date_str[:4], date_str[5:7]
        return f"30_Diary/{sub}/{year}/{month}/{date_str}.md"
    return f"30_Diary/{sub}/{date_str}.md"


def diary_day_file(config: AppConfig, ledger: str, date_str: str) -> Path:
    """某一天的日记文件路径（自动按布局展开）。"""
    return config.profile_dir / diary_rel_path(config, ledger, date_str)


def iter_diary_files(config: AppConfig, ledger: str) -> list[Path]:
    """该账本下所有日记文件，按日期（文件名）新→旧；兼容两种布局混放。"""
    base = _ledger_dir(config, ledger)
    if not base.exists() or base.is_symlink():
        return []
    files = [p for p in base.rglob("*.md") if p.is_file() and not p.is_symlink()]
    return sorted(files, key=lambda p: p.stem, reverse=True)


def normalize_diary_author(raw: str) -> str:
    """日记署名只允许 hermes / antigravity 两种来源。

    签名分歧（hermes:main / proactive / agy_ide ...）会让同一份账本看起来像多人手写，
    而账本本来就是两个客户端的流水视图。未知来源统一记为 hermes（Hermes 侧的主导者）。
    """
    clean = str(raw or "").strip().lower()
    if not clean:
        return "hermes"
    if clean.startswith(("antigravity", "agy")):
        return "antigravity"
    return "hermes"


def _check_gate(config: AppConfig, ledger: str, *, can_casual: bool = False) -> None:
    if str(ledger).strip().lower() in ("private", "lifelog") and config.memory.diary_gate and not can_casual:
        raise DiaryGateError("private diary gate is enabled")


VALID_DIARY_KINDS = frozenset({"daily", "wander"})
# 署名仅匹配短 ASCII 客户端标识（如 hermes / antigravity / hermes:main），
# 避免无署名条目正文以括号开头（如 "(下雨了) 今天心情不错"）时被误吞。
_DIARY_ENTRY_LINE_RE = re.compile(
    r"^-\s*\[(\d{2}:\d{2}(?::\d{2})?)\]\s*(?:\(([A-Za-z][A-Za-z0-9_.:-]{0,31})\))?\s*(.*)$"
)
_DIARY_TIME_HEAD_RE = re.compile(r"^-\s*\[(\d{2}:\d{2}(?::\d{2})?)\]\s*(.*)$")
_DIARY_AUTHOR_PREFIX_RE = re.compile(r"^\(([A-Za-z][A-Za-z0-9_.:-]{0,31})\)\s*")
_DIARY_OCCURRED_PREFIX_RE = re.compile(r"^\(\s*事发\s*[:：]\s*([^)]+?)\s*\)\s*")
_DIARY_WANDER_LEAD_RE = re.compile(r"^\[wander\]\s*", re.IGNORECASE)
_LIFELOG_ENTRY_LINE_RE = re.compile(
    r"^-\s*\[(\d{4}-\d{2}-\d{2})\]\s*(?:\(([^)]+)\))?\s*(.+)$"
)
_DIARY_DATE_HEADER_RE = re.compile(r"^#\s*(\d{4}-\d{2}-\d{2})\b")
_DIARY_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WANDER_PREFIX_RE = re.compile(r"^(?:\[wander\]\s*)+", re.IGNORECASE)
_WANDER_ANY_RE = re.compile(r"\[wander\]", re.IGNORECASE)
_DEDUPE_STRIP_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")


def normalize_occurred_hint(raw: str | None) -> str:
    """规范化可选事发时间锚点（去掉首尾括号、前缀与多余空白）。"""
    s = " ".join(str(raw or "").split()).strip()
    if not s:
        return ""
    m = re.match(r"^\(?\s*事发\s*[:：]\s*(.+?)\s*\)?$", s)
    if m:
        s = m.group(1).strip()
    s = s.replace("(", "").replace(")", "").strip()
    return s


def parse_diary_entry_line(raw_line: str) -> dict[str, str] | None:
    """解析单行公/私账条目，兼容 `- [HH:MM(:SS)] (事发: <hint>) (author) [wander] 正文` 等任意顺序前缀。"""
    m = _DIARY_TIME_HEAD_RE.match(str(raw_line or "").strip())
    if not m:
        return None
    time_raw = m.group(1)
    rest = m.group(2).strip()
    raw_author = ""
    occurred_hint = ""
    has_wander = False

    while rest:
        if not occurred_hint:
            mo = _DIARY_OCCURRED_PREFIX_RE.match(rest)
            if mo:
                occurred_hint = normalize_occurred_hint(mo.group(1))
                rest = rest[mo.end() :].strip()
                continue
        if not raw_author:
            ma = _DIARY_AUTHOR_PREFIX_RE.match(rest)
            if ma:
                raw_author = ma.group(1).strip()
                rest = rest[ma.end() :].strip()
                continue
        mw = _DIARY_WANDER_LEAD_RE.match(rest)
        if mw:
            has_wander = True
            rest = rest[mw.end() :].strip()
            continue
        break

    if _WANDER_ANY_RE.search(rest):
        has_wander = True
    clean_body = strip_wander_prefix(rest) or rest.strip()
    return {
        "time_raw": time_raw,
        "time_hm": time_raw[:5],
        "raw_author": raw_author,
        "occurred_hint": occurred_hint,
        "kind": "wander" if has_wander else "daily",
        "content": clean_body,
    }


def strip_wander_prefix(content: str) -> str:
    """剥离正文开头已有的 [wander] 标记（含多层），避免落盘产生重复标记。"""
    return _WANDER_PREFIX_RE.sub("", str(content or "").strip()).strip()


def _normalize_diary_for_dedupe(text: str) -> str:
    """去 [wander] 标记、空白与标点，仅保留 CJK 字符与 ASCII 字母数字（小写）。"""
    no_wander = _WANDER_ANY_RE.sub("", str(text or ""))
    return _DEDUPE_STRIP_RE.sub("", no_wander).lower()


def _cjk_bigram_jaccard(norm_a: str, norm_b: str) -> float:
    """计算规范化文本的二元组 Jaccard 相似度。"""
    if not norm_a or not norm_b:
        return 0.0
    grams_a = {norm_a[i : i + 2] for i in range(len(norm_a) - 1)} if len(norm_a) >= 2 else {norm_a}
    grams_b = {norm_b[i : i + 2] for i in range(len(norm_b) - 1)} if len(norm_b) >= 2 else {norm_b}
    union = grams_a | grams_b
    if not union:
        return 0.0
    return len(grams_a & grams_b) / len(union)


def _is_near_duplicate(
    existing_entries: Iterable[str],
    new_content: str,
    threshold: float = 0.60,
) -> bool:
    """判断新日记正文是否与已有条目近义重复（规范化后取 CJK 二元组 Jaccard 与有序子序列相似度较大值）。

    注意边界：这是字符级兜底去重，只能挡近乎照抄的重复，挡不住换措辞重述（换措辞重述的
    bigram Jaccard 常低至 0.03–0.15）。切勿把该机制当主力，也不要为挡重述而调低 0.60 阈值
    （调低会误吞不相干条目）；防换措辞重述应靠在夜间上下文注入 `<today_diary>` 让模型看见已有条目。
    """
    norm_new = _normalize_diary_for_dedupe(new_content)
    if not norm_new:
        return False
    for existing in existing_entries:
        norm_existing = _normalize_diary_for_dedupe(existing)
        if not norm_existing:
            continue
        if norm_existing == norm_new:
            return True
        sim = max(
            _cjk_bigram_jaccard(norm_existing, norm_new),
            difflib.SequenceMatcher(None, norm_existing, norm_new).ratio(),
        )
        if sim >= threshold:
            return True
    return False


def _extract_diary_entry_bodies(raw_text: str) -> list[str]:
    """从单日日记全文中提取所有条目正文（不含时间戳、事发标记与署名）。"""
    bodies: list[str] = []
    for line in raw_text.splitlines():
        parsed = parse_diary_entry_line(line)
        if parsed is None:
            continue
        body = parsed["content"].strip()
        if body:
            bodies.append(body)
    return bodies


def parse_diary_file_entries(path: Path, ledger: str) -> list[dict[str, Any]]:
    """解析单日日记文件中的所有条目，供独立情景记忆表 `diary_entries` 索引。

    返回每条字典包含：`entry_date`, `time_hm`, `author`, `kind`, `occurred_hint`, `content`, `text_hash`。
    """
    if not path.exists() or not path.is_file() or path.is_symlink():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    clean_ledger = str(ledger or "").strip().lower() or "public"
    entry_date = path.stem.strip()
    if not _DIARY_ISO_DATE_RE.match(entry_date):
        for ln in raw_text.splitlines():
            mh = _DIARY_DATE_HEADER_RE.match(ln.strip())
            if mh:
                entry_date = mh.group(1)
                break

    entries: list[dict[str, Any]] = []
    if clean_ledger == "lifelog":
        for raw_line in raw_text.splitlines():
            ml = _LIFELOG_ENTRY_LINE_RE.match(raw_line.strip())
            if not ml:
                continue
            item_date = ml.group(1).strip()
            slot_label = (ml.group(2) or "").strip()
            content = ml.group(3).strip()
            if not content:
                continue
            digest_src = f"{item_date}||lifelog|{slot_label}|{content}"
            text_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
            entries.append(
                {
                    "entry_date": item_date,
                    "time_hm": "",
                    "author": slot_label,
                    "kind": "lifelog",
                    "occurred_hint": "",
                    "content": content,
                    "text_hash": text_hash,
                }
            )
        return entries

    for raw_line in raw_text.splitlines():
        parsed = parse_diary_entry_line(raw_line)
        if parsed is None:
            continue
        content = parsed["content"].strip()
        if not content:
            continue
        time_hm = parsed["time_hm"]
        raw_author = parsed["raw_author"]
        author = normalize_diary_author(raw_author) if raw_author else ""
        kind = parsed["kind"]
        occurred_hint = parsed["occurred_hint"]
        if occurred_hint:
            digest_src = f"{entry_date}|{time_hm}|{clean_ledger}|{kind}|{occurred_hint}|{content}"
        else:
            digest_src = f"{entry_date}|{time_hm}|{clean_ledger}|{kind}|{content}"
        text_hash = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:16]
        entries.append(
            {
                "entry_date": entry_date,
                "time_hm": time_hm,
                "author": author,
                "kind": kind,
                "occurred_hint": occurred_hint,
                "content": content,
                "text_hash": text_hash,
            }
        )
    return entries


def normalize_diary_kind(raw: str | None) -> str:
    """规范化日记条目类型：仅允许 daily / wander，缺省 daily。"""
    clean = str(raw or "daily").strip().lower()
    if not clean:
        return "daily"
    if clean not in VALID_DIARY_KINDS:
        raise ValueError(f"不支持的 diary kind: {raw!r}（仅支持 daily / wander）")
    return clean


def append_diary(
    config: AppConfig,
    *,
    ledger: str,
    content: str,
    author: str = "",
    kind: str = "daily",
    occurred_hint: str = "",
    can_casual: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """向指定账本（public/private）的当日文件原子追加一条记录。"""
    clean_ledger = str(ledger or "").strip().lower()
    _check_gate(config, clean_ledger, can_casual=can_casual)
    clean_kind = normalize_diary_kind(kind)

    raw_stripped = strip_wander_prefix(content)
    inline_hint = ""
    mo = _DIARY_OCCURRED_PREFIX_RE.match(raw_stripped)
    if mo:
        inline_hint = normalize_occurred_hint(mo.group(1))
        raw_stripped = strip_wander_prefix(raw_stripped[mo.end() :])
    clean_occurred_hint = normalize_occurred_hint(occurred_hint) or inline_hint
    clean_content = raw_stripped.strip()
    if not clean_content:
        raise ValueError("diary content 不能为空")

    cur = now or dt.datetime.now()
    date_str = cur.strftime("%Y-%m-%d")
    time_str = cur.strftime("%H:%M:%S")

    target_file = diary_day_file(config, clean_ledger, date_str)
    target_file.parent.mkdir(parents=True, exist_ok=True)

    existing: str | None = None
    existing_entries: list[str] = []
    if target_file.exists():
        existing = target_file.read_text(encoding="utf-8")
        existing_entries = _extract_diary_entry_bodies(existing)

    dedupe_threshold = float(getattr(config.memory.proactive, "diary_dedupe_similarity", 0.60))
    if existing_entries and _is_near_duplicate(existing_entries, clean_content, threshold=dedupe_threshold):
        return {
            "ok": True,
            "skipped_duplicate": True,
            "ledger": clean_ledger,
            "kind": clean_kind,
            "date": date_str,
            "path": str(target_file),
        }

    # 跨天去重：昨天/前天写过的事，今天再写一遍只会变成重复归纳。
    # 阈值比同天略高，避免把「同一件事有新进展」误判成重复。
    cross_days = max(0, int(getattr(config.memory.proactive, "nightly_recent_diary_days", 3)))
    cross_threshold = min(0.9, dedupe_threshold + 0.15)
    if cross_days > 0:
        recent_bodies: list[str] = []
        base_dir = _ledger_dir(config, clean_ledger)
        if base_dir.exists() and not base_dir.is_symlink():
            target_date = cur.date()
            for offset in range(1, cross_days + 1):
                day_str = (target_date - dt.timedelta(days=offset)).isoformat()
                year, month = day_str[:4], day_str[5:7]
                # 按日期精确拼接候选路径，同时兼容 year_month 与 flat 两种布局，不再全目录 rglob
                for other in (
                    base_dir / year / month / f"{day_str}.md",
                    base_dir / f"{day_str}.md",
                ):
                    if not other.exists() or other.is_symlink() or not other.is_file():
                        continue
                    try:
                        recent_bodies.extend(
                            _extract_diary_entry_bodies(
                                other.read_text(encoding="utf-8", errors="replace")
                            )
                        )
                    except OSError:
                        continue
        if recent_bodies and _is_near_duplicate(recent_bodies, clean_content, threshold=cross_threshold):
            return {
                "ok": True,
                "skipped_duplicate": True,
                "skipped_duplicate_scope": "recent_days",
                "ledger": clean_ledger,
                "kind": clean_kind,
                "date": date_str,
                "path": str(target_file),
            }

    max_entries = int(getattr(config.memory.proactive, "diary_max_entries_per_day", 0))
    if max_entries > 0 and len(existing_entries) >= max_entries:
        return {
            "ok": True,
            "skipped_limit": True,
            "ledger": clean_ledger,
            "kind": clean_kind,
            "date": date_str,
            "path": str(target_file),
        }

    clean_author = normalize_diary_author(author)
    occ_tag = f" (事发: {clean_occurred_hint})" if clean_occurred_hint else ""
    tag = f" ({clean_author})" if clean_author else ""
    kind_tag = " [wander]" if clean_kind == "wander" else ""
    line = f"- [{time_str}]{occ_tag}{tag}{kind_tag} {clean_content}\n"

    if existing is not None:
        if existing and not existing.endswith("\n"):
            existing += "\n"
        new_text = existing + line
    else:
        header = f"# {date_str} ({clean_ledger})\n\n"
        new_text = header + line

    atomic_write_text(target_file, new_text)
    return {
        "ok": True,
        "ledger": clean_ledger,
        "kind": clean_kind,
        "occurred_hint": clean_occurred_hint,
        "date": date_str,
        "path": str(target_file),
    }


def today_diary_status(config: AppConfig, ledger: str = "public") -> dict[str, Any]:
    """返回今日某账本的条数与最后一条的作者/时间——只给元信息，绝不给正文。

    用途：让客户端每轮都能看见「今天这栏我还没写」，把记日记从「临场想起来」
    变成「机制里一直在提示」。正文永远不进上下文，日记仍排除在检索索引之外。
    """
    clean_ledger = str(ledger or "").strip().lower()
    today = dt.date.today().isoformat()
    today_file = diary_day_file(config, clean_ledger, today)

    status: dict[str, Any] = {
        "ledger": clean_ledger,
        "date": today,
        "count": 0,
        "last_time": "",
        "last_author": "",
    }
    if not today_file.exists():
        return status

    try:
        raw = today_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return status

    count = 0
    last_time = ""
    last_author = ""
    # 行格式：- [HH:MM:SS] (事发: ...)? (client_id)? 正文
    for line in raw.splitlines():
        parsed = parse_diary_entry_line(line)
        if parsed is None:
            continue
        count += 1
        last_time = parsed["time_raw"]
        last_author = display_client_id(parsed["raw_author"])

    status.update({"count": count, "last_time": last_time, "last_author": last_author})
    return status


def read_diary(
    config: AppConfig,
    *,
    ledger: str,
    recent_days: int = 3,
    can_casual: bool = False,
) -> dict[str, Any]:
    """读取指定账本最近 N 天的日记文件。"""
    clean_ledger = str(ledger or "").strip().lower()
    _check_gate(config, clean_ledger, can_casual=can_casual)

    days = max(1, min(30, int(recent_days)))
    target_dir = _ledger_dir(config, clean_ledger)
    if not target_dir.exists():
        return {"ledger": clean_ledger, "gate": config.memory.diary_gate, "entries": []}

    md_files = iter_diary_files(config, clean_ledger)[:days]
    entries: list[dict[str, str]] = []
    for f in md_files:
        entries.append(
            {
                "date": f.stem,
                "path": str(f),
                "content": f.read_text(encoding="utf-8"),
            }
        )
    return {
        "ledger": clean_ledger,
        "gate": config.memory.diary_gate,
        "entries": entries,
    }


def collect_recent_diary_context(
    config: AppConfig,
    *,
    exclude_date: str | dt.date | None = None,
    days: int = 3,
    max_chars: int = 4000,
) -> str:
    """收集最近 N 天（不含 exclude_date 当天）的公/私账条目，按日期升序压成单行列表。

    单行格式：`YYYY-MM-DD 公|私 [hh:mm:ss] 正文`。
    总字符数受 max_chars 限制；超出时从最旧的条目开始丢弃。
    """
    eff_days = int(days)
    eff_max = int(max_chars)
    if eff_days <= 0 or eff_max <= 0:
        return ""

    if isinstance(exclude_date, dt.date):
        ref_date = exclude_date
    elif isinstance(exclude_date, str) and exclude_date.strip():
        try:
            ref_date = dt.date.fromisoformat(exclude_date.strip()[:10])
        except ValueError:
            ref_date = dt.date.today()
    else:
        ref_date = dt.date.today()

    min_date = ref_date - dt.timedelta(days=eff_days)
    # (date_str, time_str, ledger_order, line_idx, formatted_line)
    records: list[tuple[str, str, int, int, str]] = []
    for ledger, label, order in (("public", "公", 0), ("private", "私", 1)):
        target_dir = _ledger_dir(config, ledger)
        if not target_dir.exists() or target_dir.is_symlink():
            continue
        for md in sorted(iter_diary_files(config, ledger), key=lambda p: p.stem):
            if md.is_symlink():
                continue
            try:
                file_date = dt.date.fromisoformat(md.stem)
            except ValueError:
                continue
            if not (min_date <= file_date < ref_date):
                continue
            try:
                raw = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, raw_line in enumerate(raw.splitlines()):
                parsed = parse_diary_entry_line(raw_line)
                if parsed is None:
                    continue
                time_str = parsed["time_raw"]
                body = " ".join(parsed["content"].split()).strip()
                if not body:
                    continue
                prefix_parts: list[str] = []
                if parsed["occurred_hint"]:
                    prefix_parts.append(f"(事发: {parsed['occurred_hint']})")
                if parsed["kind"] == "wander":
                    prefix_parts.append("[wander]")
                display_body = f"{' '.join(prefix_parts)} {body}".strip() if prefix_parts else body
                formatted = f"{md.stem} {label} [{time_str}] {display_body}"
                records.append((md.stem, time_str, order, idx, formatted))

    if not records:
        return ""

    records.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    lines = [r[4] for r in records]

    # 超出预算时从最旧的开始丢弃，尽量保留最新条目
    while len(lines) > 1 and sum(len(ln) for ln in lines) + (len(lines) - 1) > eff_max:
        lines.pop(0)
    joined = "\n".join(lines)
    if len(joined) > eff_max:
        joined = joined[:eff_max]
    return joined


def _resolve_window_date_str(window_id: str | dt.date | None) -> str:
    """将窗口日期规范化为 YYYY-MM-DD；非法或为空时返回空串。"""
    if isinstance(window_id, dt.date):
        return window_id.isoformat()
    if isinstance(window_id, str) and window_id.strip():
        try:
            return dt.date.fromisoformat(window_id.strip()[:10]).isoformat()
        except ValueError:
            return ""
    return ""


def count_diary_entries_for_date(
    config: AppConfig,
    *,
    ledger: str,
    window_id: str | dt.date | None,
) -> int:
    """直接读取指定日期的日记文件并统计有效条目数（不读索引）。"""
    date_str = _resolve_window_date_str(window_id)
    if not date_str:
        return 0
    target_dir = _ledger_dir(config, ledger)
    if not target_dir.exists() or target_dir.is_symlink():
        return 0
    md = diary_day_file(config, ledger, date_str)
    if not md.exists() or md.is_symlink():
        return 0
    try:
        raw = md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    return len(_extract_diary_entry_bodies(raw))


def _truncate_lines_to_budget(lines: list[str], max_chars: int, *, omit_idx: int | None = None) -> str:
    """在尽量保留所有行（含省略提示行）的前提下，将多行文本压缩到 max_chars 以内。"""
    joined = "\n".join(lines)
    if len(joined) <= max_chars:
        return joined

    newline_chars = max(0, len(lines) - 1)
    omit_len = len(lines[omit_idx]) if omit_idx is not None else 0
    entry_indices = [i for i in range(len(lines)) if i != omit_idx]
    avail = max_chars - newline_chars - omit_len
    if not entry_indices or avail < len(entry_indices) * 4:
        return joined[:max_chars]

    # 按剩余预算均分给需要截断的条目行，短行不浪费配额
    lengths = {i: len(lines[i]) for i in entry_indices}
    capped: dict[int, int] = {}
    remaining_indices = list(entry_indices)
    remaining_budget = avail
    while remaining_indices:
        share = remaining_budget // len(remaining_indices)
        short = [i for i in remaining_indices if lengths[i] <= share]
        if not short:
            for idx_pos, i in enumerate(remaining_indices):
                extra = 1 if idx_pos < (remaining_budget % len(remaining_indices)) else 0
                capped[i] = max(1, share + extra)
            break
        for i in short:
            capped[i] = lengths[i]
            remaining_budget -= lengths[i]
        remaining_indices = [i for i in remaining_indices if i not in capped]

    out_lines: list[str] = []
    for i, ln in enumerate(lines):
        if i == omit_idx:
            out_lines.append(ln)
            continue
        lim = capped.get(i, len(ln))
        if len(ln) <= lim:
            out_lines.append(ln)
        elif lim >= 2:
            out_lines.append(ln[: lim - 1] + "…")
        else:
            out_lines.append(ln[:lim])
    result = "\n".join(out_lines)
    if len(result) > max_chars:
        result = result[:max_chars]
    return result


def collect_today_diary_entries(
    config: AppConfig,
    *,
    window_id: str | dt.date | None,
    max_chars: int = 3000,
) -> str:
    """收集当天（window_id）已写下的公/私账条目，按时间升序输出 `[hh:mm:ss] 公|私 <正文>`。

    - 当天公/私账文件均不存在或无条目时返回空串。
    - 总长超出 max_chars 时，优先保留最早 2 条 + 最近 2 条，中间插入 `…（省略 N 条）`；
      若仍超限则按预算截断条目行，保证输出总长不超过 max_chars。
    """
    eff_max = int(max_chars)
    date_str = _resolve_window_date_str(window_id)
    if eff_max <= 0 or not date_str:
        return ""

    # (time_str, ledger_order, line_idx, formatted_line)
    records: list[tuple[str, int, int, str]] = []
    for ledger, label, order in (("public", "公", 0), ("private", "私", 1)):
        target_dir = _ledger_dir(config, ledger)
        if not target_dir.exists() or target_dir.is_symlink():
            continue
        md = diary_day_file(config, ledger, date_str)
        if not md.exists() or md.is_symlink():
            continue
        try:
            raw = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for idx, raw_line in enumerate(raw.splitlines()):
            parsed = parse_diary_entry_line(raw_line)
            if parsed is None:
                continue
            time_str = parsed["time_raw"]
            body = " ".join(parsed["content"].split()).strip()
            if not body:
                continue
            prefix_parts: list[str] = []
            if parsed["occurred_hint"]:
                prefix_parts.append(f"(事发: {parsed['occurred_hint']})")
            if parsed["kind"] == "wander":
                prefix_parts.append("[wander]")
            display_body = f"{' '.join(prefix_parts)} {body}".strip() if prefix_parts else body
            records.append((time_str, order, idx, f"[{time_str}] {label} {display_body}"))

    if not records:
        return ""

    records.sort(key=lambda r: (r[0], r[1], r[2]))
    lines = [r[3] for r in records]
    joined = "\n".join(lines)
    if len(joined) <= eff_max:
        return joined

    if len(lines) > 4:
        omitted = len(lines) - 4
        kept = lines[:2] + [f"…（省略 {omitted} 条）"] + lines[-2:]
        return _truncate_lines_to_budget(kept, eff_max, omit_idx=2)

    return _truncate_lines_to_budget(lines, eff_max)
