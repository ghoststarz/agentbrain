"""BOX.md：与他交换小东西的盒子（收件 / 发件 / 保险柜）。

约定（用户 2026-11-29 定）：

* 三个板块都用 ``### 标题`` 开头：``### 收件`` / ``### 发件`` / ``### 保险柜``。
* 收件与发件里每条一个 Obsidian 勾选框 + 日期：``- [ ] 2026-11-30 — 内容``；
  打勾 = 已读/已收。解析要宽容：没有勾选框的裸条目也算一条未读。
* **保险柜永不进索引、永不进复盘、永不被引用**：本模块只读收件/发件，
  写回时除目标行外一个字节都不动。
* 文件只有一个，写入走 ``atomic_write_text``。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

BOX_REL = "20_LongTerm/Entities/BOX.md"
SECTIONS = ("收件", "发件", "保险柜")
_HEADING_RE = re.compile(r"^###\s+(收件|发件|保险柜)\s*$")
_VAULT_HEADING_RE = re.compile(r"^\s*#{2,6}\s*保险柜\s*$")
_ITEM_RE = re.compile(r"^(?P<indent>\s*)[-*]\s+(?P<box>\[[ xX]\])?\s*(?P<rest>.*)$")
_DATE_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})[\s—–\-:：]*\s*(?P<body>.*)$")
DEFAULT_BOX_TEXT = """# BOX

### 收件

### 发件

### 保险柜
"""

MAX_BOX_BLOCK_CHARS = 1200
MAX_BOX_ITEMS = 8


@dataclass(frozen=True)
class BoxItem:
    """收件/发件里的一条。``index`` 是「未读序号」（1-based），只在未读列表内有意义。"""

    line_no: int
    section: str
    checked: bool
    has_box: bool
    date: str
    text: str
    raw: str


def box_path(profile_dir: Path) -> Path:
    return Path(profile_dir) / BOX_REL


def strip_box_vault_section(raw_text: str) -> str:
    """物理切掉 BOX.md 中「保险柜」标题行（兼容 ##/### 及前后空格）及其后的全部内容。

    只保留收件/发件及前面的 frontmatter 与正文，确保保险柜内容绝不经由任何读接口泄露。
    """
    if not raw_text:
        return ""
    kept: list[str] = []
    for line in raw_text.splitlines(keepends=True):
        if _VAULT_HEADING_RE.match(line.rstrip("\r\n")):
            break
        kept.append(line)
    if not kept:
        return ""
    stripped = "".join(kept).rstrip()
    return (stripped + "\n") if stripped else ""


def _parse_item(line: str, section: str, line_no: int) -> BoxItem | None:
    m = _ITEM_RE.match(line.rstrip("\n"))
    if not m:
        return None
    rest = m.group("rest").strip()
    if not rest:
        return None
    box = m.group("box")
    checked = bool(box) and box.strip().lower() == "[x]"
    date = ""
    text = rest
    dm = _DATE_RE.match(rest)
    if dm:
        date = dm.group("date")
        text = dm.group("body").strip()
    return BoxItem(
        line_no=line_no,
        section=section,
        checked=checked,
        has_box=box is not None,
        date=date,
        text=text,
        raw=line,
    )


def parse_box(text: str) -> list[BoxItem]:
    """按出现顺序返回收件/发件里的条目（保险柜完全不解析）。"""
    items: list[BoxItem] = []
    section = ""
    for idx, line in enumerate(text.splitlines()):
        h = _HEADING_RE.match(line.strip())
        if h:
            section = h.group(1)
            continue
        if section in ("收件", "发件"):
            item = _parse_item(line, section, idx)
            if item is not None:
                items.append(item)
    return items


def unread_items(text: str, section: str = "收件") -> list[BoxItem]:
    return [it for it in parse_box(text) if it.section == section and not it.checked]


def format_box_block(text: str) -> str:
    """给复盘模型看的 `<box>` 块：只列收件里未读的条目，编号从 1 起。"""
    items = unread_items(text, "收件")
    if not items:
        return ""
    lines: list[str] = []
    used = 0
    for n, it in enumerate(items[:MAX_BOX_ITEMS], start=1):
        body = " ".join(it.text.split())
        stamp = f"[{it.date}] " if it.date else ""
        line = f"#{n} {stamp}{body}"
        if used + len(line) > MAX_BOX_BLOCK_CHARS and lines:
            lines.append(f"…还有 {len(items) - (n - 1)} 条未读")
            break
        lines.append(line)
        used += len(line)
    return "<box>\n" + "\n".join(lines) + "\n</box>"


def _section_span(lines: list[str], section: str) -> tuple[int, int] | None:
    """返回板块标题行之后到下一个板块标题之前的内容行区间 [start, end)。"""
    start = None
    for i, line in enumerate(lines):
        if _HEADING_RE.match(line.strip()):
            if start is not None:
                return start, i
            if _HEADING_RE.match(line.strip()).group(1) == section:  # type: ignore[union-attr]
                start = i + 1
    if start is None:
        return None
    return start, len(lines)


def _insert_line(lines: list[str], section: str, new_line: str) -> list[str]:
    span = _section_span(lines, section)
    if span is None:
        # 板块不存在：在文件末尾补一个（保险柜一定在最后，所以新板块插在它前面）
        idx = len(lines)
        for i, line in enumerate(lines):
            m = _HEADING_RE.match(line.strip())
            if m and m.group(1) == "保险柜":
                idx = i
                break
        block = [f"### {section}", "", new_line, ""]
        return lines[:idx] + block + lines[idx:]
    start, end = span
    insert_at = start
    for i in range(start, end):
        if lines[i].strip():
            insert_at = i + 1
    return lines[:insert_at] + [new_line] + lines[insert_at:]


def append_outbox(text: str, content: str, event_date: str) -> str:
    """在发件末尾追加一条未读条目。"""
    body = " ".join(str(content or "").split())
    if not body:
        raise ValueError("发件内容为空")
    new_line = f"- [ ] {event_date} — {body}"
    lines = text.splitlines()
    lines = _insert_line(lines, "发件", new_line)
    return "\n".join(lines).rstrip("\n") + "\n"


def mark_received(text: str, indexes: list[int], note: str = "") -> tuple[str, list[str]]:
    """把收件里指定序号的未读条目打勾，并在行尾注明去向。

    返回 (新正文, 被标记的条目描述列表)；没有任何命中时抛 ValueError。
    """
    items = unread_items(text, "收件")
    picked = []
    for raw_idx in indexes:
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if 1 <= idx <= len(items):
            picked.append(items[idx - 1])
    if not picked:
        raise ValueError("box_receive 没有命中任何未读收件条目")

    lines = text.splitlines()
    suffixes: list[str] = []
    note_text = " ".join(str(note or "").split())
    for it in picked:
        line = lines[it.line_no]
        if it.has_box:
            line = re.sub(r"\[\s\]", "[x]", line, count=1)
        else:
            line = re.sub(r"^(\s*[-*]\s+)", r"\1[x] ", line, count=1)
        if note_text:
            line = f"{line.rstrip()} · {note_text}"
        lines[it.line_no] = line
        stamp = f"[{it.date}] " if it.date else ""
        suffixes.append(f"{stamp}{it.text}")
    return "\n".join(lines).rstrip("\n") + "\n", suffixes
