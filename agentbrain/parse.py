"""Markdown 笔记解析模块：Frontmatter 契约、全量 Wikilink 语法与类型化关系提取。"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import yaml

# 非 Markdown 附件扩展名，遇到 ![[图.png]] 时不建边
_NON_NOTE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".bmp",
    ".ico",
    ".tiff",
    ".pdf",
    ".mp3",
    ".mp4",
    ".wav",
    ".ogg",
    ".mov",
    ".avi",
    ".zip",
    ".tar",
    ".gz",
    ".7z",
    ".csv",
    ".xlsx",
    ".docx",
    ".pptx",
}

# 匹配 ![[target]] 或 [[target]]
_WIKILINK_RE = re.compile(r"(!?)\[\[([^\[\]\r\n]+?)\]\]")
# 匹配普通 Markdown 链接 [text](target)，排除图片 ![alt](src)
_MDLINK_RE = re.compile(r"(?<!!)\[([^\[\]\r\n]*?)\]\(([^()\r\n]+?)\)")
# 匹配行首类型化关系，例如 "- requires [[X]]" 或 "* supports [[X]]"
_TYPED_REL_PREFIX_RE = re.compile(r"^\s*[-*]\s+([A-Za-z_][A-Za-z0-9_-]*)\s+$")
# 匹配 ### 三级小节标题、section_key 注释与末尾元信息二级标题
_H3_HEADING_RE = re.compile(r"^###\s+(.+?)\s*$")
_SECTION_KEY_COMMENT_RE = re.compile(r"^<!--\s*section_key:\s*(.+?)\s*-->$")
_TAIL_META_H2_RE = re.compile(r"^##\s+(?:关联|来源)\s*$")
_H1_OR_H2_RE = re.compile(r"^#{1,2}\s+")
_MANAGED_END_MARKER = "<!-- agentbrain:managed:end -->"
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_DEPRECATED_QUOTE_LINE_RE = re.compile(r"^\s*>\s*(?:\*\*|__)?已废止.*$", re.MULTILINE)
_HEADING_EDGE_PUNCT = " \t\r\n.,;:!?\"'`~()[]{}<>-_=+/\\|·•—–，。；：！？、“”‘’（）【】《》「」『』"


def sanitize_for_index(text: str) -> str:
    """净化送入 FTS5 与分块的文本：剥离所有 HTML 注释与正文 `> 已废止...` 引用行。

    仅作用于索引/检索侧，不修改磁盘上的原始 Markdown 文件。
    """
    cleaned = _HTML_COMMENT_RE.sub("", str(text or ""))
    cleaned = _DEPRECATED_QUOTE_LINE_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def normalize_section_key(raw: Any) -> str | None:
    """规范化显式 section_key（与 proactive_apply._normalize_section_key 口径一致）。"""
    s = str(raw or "").strip()
    if not s:
        return None
    s = " ".join(s.replace("-->", "").split())
    return s or None


def make_heading_section_key(heading: str) -> str:
    """无显式 section_key 时，由 ### 标题生成稳定的回退键 '__h:<normalized>'。"""
    s = str(heading or "").strip()
    s = re.sub(r"^#+\s*", "", s).strip()
    s = " ".join(s.split())
    trimmed = s.strip(_HEADING_EDGE_PUNCT)
    core = (trimmed or s).lower()
    return f"__h:{core}"


@dataclass(frozen=True)
class ParsedSection:
    """解析出的单个 ### 三级小节。"""

    key: str
    heading: str
    text: str


@dataclass(frozen=True)
class ParsedLink:
    """解析出的一条知识图谱边。"""

    dst_title: str
    anchor: str | None
    embed: int
    relation: str
    context_line: str


@dataclass
class ParsedNote:
    """解析后的完整笔记结构。"""

    path: Path
    title: str
    h1: str | None
    frontmatter: dict[str, Any]
    body: str
    chunks: list[str] = field(default_factory=list)
    chunk_sections: list[tuple[str, str]] = field(default_factory=list)
    sections: list[ParsedSection] = field(default_factory=list)
    links: list[ParsedLink] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    keys2: list[str] = field(default_factory=list)
    order: int = 100


def normalize_trigger_keys(val: Any) -> list[str]:
    """将 frontmatter 中的 keys / keys2 规范化为去重后的非空字符串列表。"""
    if val is None:
        return []
    raw_items = [val] if isinstance(val, str) else (val if isinstance(val, list) else [])
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        if item is None:
            continue
        cleaned = str(item).strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def normalize_trigger_order(val: Any, default: int = 100) -> int:
    """将 frontmatter 中的 order 规范化为整数（默认 100）。"""
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _normalize_yaml_value(val: Any) -> Any:
    """递归将 YAML 解析出的 date/datetime 转为 ISO 字符串，便于 JSON 序列化。"""
    if isinstance(val, (dt.date, dt.datetime)):
        return val.isoformat()
    if isinstance(val, list):
        return [_normalize_yaml_value(v) for v in val]
    if isinstance(val, dict):
        return {str(k): _normalize_yaml_value(v) for k, v in val.items()}
    return val


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """分离 YAML Frontmatter 与 Markdown 正文。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized

    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        # 检查文件是否以 "\n---" 结尾（无正文）
        if normalized.endswith("\n---"):
            raw_yaml = normalized[4:-4]
            body = ""
        else:
            return {}, normalized
    else:
        raw_yaml = normalized[4:end_idx]
        body = normalized[end_idx + 5 :]

    parsed = yaml.safe_load(raw_yaml)
    if not isinstance(parsed, dict):
        return {}, body
    return _normalize_yaml_value(parsed), body


def _parse_wikilink_target(inner: str) -> tuple[str, str | None] | None:
    """解析 [[笔记#小节|别名]] 中的目标标题与锚点。"""
    target_part = inner.split("|", 1)[0].strip()
    if not target_part:
        return None

    anchor: str | None = None
    if "#" in target_part:
        note_part, anchor_part = target_part.split("#", 1)
        note_part = note_part.strip()
        anchor = anchor_part.strip() or None
    else:
        note_part = target_part

    if not note_part:
        return None

    # 若带有路径，取最后一段 stem（去掉 .md 后缀，保留其它扩展名供过滤判断）
    suffix = Path(note_part).suffix.lower()
    if suffix in _NON_NOTE_EXTENSIONS:
        return None
    if suffix == ".md":
        note_part = note_part[:-3]
    else:
        # 若有路径分隔符如 folder/note，取最后一段
        if "/" in note_part or "\\" in note_part:
            note_part = Path(note_part).name

    return note_part, anchor


def extract_links(body: str) -> list[ParsedLink]:
    """从 Markdown 正文中提取所有双链、vault 内 .md 相对链接与类型化关系。"""
    links: list[ParsedLink] = []
    for raw_line in body.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue

        # 1. 提取 [[...]] 和 ![[...]]
        for m in _WIKILINK_RE.finditer(line):
            is_embed = m.group(1) == "!"
            parsed_target = _parse_wikilink_target(m.group(2))
            if parsed_target is None:
                continue
            dst_title, anchor = parsed_target

            relation = "links_to"
            if not is_embed:
                prefix = line[: m.start()]
                rel_match = _TYPED_REL_PREFIX_RE.match(prefix)
                if rel_match:
                    relation = rel_match.group(1).lower()

            links.append(
                ParsedLink(
                    dst_title=dst_title,
                    anchor=anchor,
                    embed=1 if is_embed else 0,
                    relation=relation,
                    context_line=line,
                )
            )

        # 2. 提取 [文字](相对.md)
        for m in _MDLINK_RE.finditer(line):
            href = m.group(2).strip()
            # 去掉可选 title，如 (foo.md "title")
            if " " in href and not href.startswith("<"):
                href = href.split(" ", 1)[0]
            href = href.strip("<>")
            lower_href = href.lower()
            if lower_href.startswith(("http://", "https://", "mailto:", "file://", "#")):
                continue

            anchor: str | None = None
            if "#" in href:
                path_part, anchor_part = href.split("#", 1)
                anchor = anchor_part.strip() or None
            else:
                path_part = href

            path_part = unquote(path_part.strip())
            if not path_part.lower().endswith(".md"):
                continue

            dst_title = Path(path_part).stem
            if not dst_title:
                continue

            links.append(
                ParsedLink(
                    dst_title=dst_title,
                    anchor=anchor,
                    embed=0,
                    relation="links_to",
                    context_line=line,
                )
            )

    return links


def extract_h1(body: str) -> str | None:
    """提取正文中的第一个一级标题。"""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip()
    return None


def _chunk_paragraphs(text: str, max_chunk_chars: int = 500) -> list[str]:
    """将单段文本按空行切分并按 max_chunk_chars 合块。"""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    if not paragraphs:
        return []

    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        if len(para) > max_chunk_chars:
            if current:
                chunks.append(current)
                current = ""
            for i in range(0, len(para), max_chunk_chars):
                chunks.append(para[i : i + max_chunk_chars])
            continue

        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chunk_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = para

    if current:
        chunks.append(current)
    return chunks


def chunk_body(title: str, body: str, max_chunk_chars: int = 500) -> list[str]:
    """将笔记正文切分为适合索引与摘要展示的文本块。"""
    chunks = _chunk_paragraphs(body, max_chunk_chars=max_chunk_chars)
    if not chunks:
        return [title]

    # 确保首块包含笔记文件名标题，以便标题词直接可检索
    if chunks and title not in chunks[0]:
        chunks[0] = f"{title}\n{chunks[0]}"
    return chunks


def chunk_body_with_sections(
    title: str,
    body: str,
    max_chunk_chars: int = 500,
) -> tuple[list[str], list[tuple[str, str]], list[ParsedSection]]:
    """先按 ### 小节切段、段内再按 max_chunk_chars 分块，产出 chunks / chunk_sections / sections。"""
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")

    # 每个段为 (is_section, heading, lines)
    raw_segments: list[tuple[bool, str, list[str]]] = []
    cur_is_sec = False
    cur_heading = ""
    cur_lines: list[str] = []
    in_tail_meta = False

    def _flush() -> None:
        nonlocal cur_lines
        if cur_is_sec or any(ln.strip() for ln in cur_lines):
            raw_segments.append((cur_is_sec, cur_heading, cur_lines))
        cur_lines = []

    for raw_line in normalized.splitlines():
        stripped = raw_line.strip()
        if _TAIL_META_H2_RE.match(stripped):
            _flush()
            in_tail_meta = True
            cur_is_sec = False
            cur_heading = ""
            cur_lines = [raw_line]
            continue
        if stripped == _MANAGED_END_MARKER:
            _flush()
            cur_is_sec = False
            cur_heading = ""
            cur_lines = [raw_line]
            continue
        if not in_tail_meta:
            m_h3 = _H3_HEADING_RE.match(stripped)
            if m_h3:
                _flush()
                cur_is_sec = True
                cur_heading = m_h3.group(1).strip()
                cur_lines = [raw_line]
                continue
        if _H1_OR_H2_RE.match(stripped):
            _flush()
            cur_is_sec = False
            cur_heading = ""
            cur_lines = [raw_line]
            continue
        cur_lines.append(raw_line)

    _flush()

    chunks: list[str] = []
    chunk_sections: list[tuple[str, str]] = []
    sections: list[ParsedSection] = []

    for is_sec, heading, lines in raw_segments:
        if is_sec:
            sec_key: str | None = None
            body_lines: list[str] = []
            checked_first = False
            # lines[0] 是 "### <heading>"
            for ln in lines[1:]:
                if not checked_first and not ln.strip():
                    continue
                if not checked_first:
                    checked_first = True
                    m_key = _SECTION_KEY_COMMENT_RE.match(ln.strip())
                    if m_key:
                        sec_key = normalize_section_key(m_key.group(1))
                        continue
                body_lines.append(ln)
            resolved_key = sec_key if sec_key else make_heading_section_key(heading)
            sec_text = "\n".join(body_lines).strip()
            sections.append(ParsedSection(key=resolved_key, heading=heading, text=sec_text))

            # 先完成 section_key 提取，再净化送入 FTS5 / chunks 的文本
            seg_text = sanitize_for_index("\n".join(lines))
            seg_chunks = _chunk_paragraphs(seg_text, max_chunk_chars=max_chunk_chars)
            for ch in seg_chunks:
                chunks.append(ch)
                chunk_sections.append((resolved_key, heading))
        else:
            seg_text = sanitize_for_index("\n".join(lines))
            seg_chunks = _chunk_paragraphs(seg_text, max_chunk_chars=max_chunk_chars)
            for ch in seg_chunks:
                chunks.append(ch)
                chunk_sections.append(("", ""))

    if not chunks:
        return [title], [("", "")], sections

    if chunks and title not in chunks[0]:
        chunks[0] = f"{title}\n{chunks[0]}"
    return chunks, chunk_sections, sections


def parse_note(path: Path, text: str) -> ParsedNote:
    """解析单篇 Markdown 笔记（Frontmatter + 按小节分块 + 双链）。"""
    fm, body = split_frontmatter(text)
    title = path.stem
    h1 = extract_h1(body)
    links = extract_links(body)
    chunks, chunk_sections, sections = chunk_body_with_sections(title, body)
    keys = normalize_trigger_keys(fm.get("keys"))
    keys2 = normalize_trigger_keys(fm.get("keys2"))
    order = normalize_trigger_order(fm.get("order"), default=100)
    return ParsedNote(
        path=path,
        title=title,
        h1=h1,
        frontmatter=fm,
        body=body,
        chunks=chunks,
        chunk_sections=chunk_sections,
        sections=sections,
        links=links,
        keys=keys,
        keys2=keys2,
        order=order,
    )
