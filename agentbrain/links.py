"""链接维护三道护栏：全库链接审计、笔记改名级联、20_LongTerm 命名契约校验。"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from agentbrain.atomic import _replace_with_retry, _unlink_with_retry, atomic_write_text
from agentbrain.parse import extract_links, split_frontmatter

# 20_LongTerm/ 命名契约（硬参数）：
# 必须匹配 ^(FACT|ADR|PROJ)-\d{2}-.+$（含 .md 后缀），或属于白名单。
LONGTERM_FILENAME_RE = re.compile(r"^(FACT|ADR|PROJ)-\d{2}-.+\.md$")
LONGTERM_MOC_RE = re.compile(r"^MOC-.+\.md$")
LONGTERM_WHITELIST = frozenset({"STATE.md", "BOX.md", "_Overview.md", "COGNITION.md"})
LONGTERM_PREFIX_RE = re.compile(r"^(FACT|ADR|PROJ)-(\d{2})-(.+)$")

# 围栏代码块开闭标记（CommonMark：最多 3 个前导空格，至少 3 个 ` 或 ~）
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
# 双链匹配（保留前缀 ! 与括号内部，用于 rename 级联替换）
_WIKILINK_SPAN_RE = re.compile(r"(!?)\[\[([^\[\]\r\n]+?)\]\]")
# 安全文件名清洗（与 server.py / proactive_apply.py 口径一致）
_UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def effective_longterm_whitelist(
    config: Any = None,
    extra_whitelist: Iterable[str] | None = None,
) -> frozenset[str]:
    """合并基础白名单、PersonaConfig.entity_whitelist 与调用方附加白名单。"""
    allowed: set[str] = set(LONGTERM_WHITELIST)
    if isinstance(config, (set, frozenset, list, tuple)) and extra_whitelist is None:
        extra_whitelist = config
        config = None

    if config is not None:
        mem = getattr(config, "memory", None)
        persona = getattr(mem, "persona", None) if mem is not None else getattr(config, "persona", None)
        if persona is None and hasattr(config, "entity_whitelist"):
            persona = config
        if persona is not None:
            for item in getattr(persona, "entity_whitelist", ()) or ():
                clean = str(item or "").strip()
                if clean:
                    allowed.add(clean)
            cog_file = str(getattr(persona, "cognition_file", "") or "").strip()
            if cog_file:
                allowed.add(cog_file)
            agent_name = str(getattr(persona, "agent_name", "") or "").strip()
            if agent_name and agent_name != "Assistant":
                allowed.add(f"{agent_name}.md")

    if extra_whitelist is not None:
        for item in extra_whitelist:
            clean = str(item or "").strip()
            if clean:
                allowed.add(clean)
    return frozenset(allowed)


def validate_longterm_filename(
    rel_path: str,
    config: Any = None,
    *,
    extra_whitelist: Iterable[str] | None = None,
) -> None:
    """校验 20_LongTerm/ 下的新建或改名文件名是否符合命名契约。

    仅对 20_LongTerm/ 生效；10_Working/、30_Diary/、90_Archive/ 等不受限。
    不合规时抛出 BatchValidationError（HTTP 侧映射为 400）。
    """
    norm = str(rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm.lower().startswith("20_longterm/"):
        return

    whitelist = effective_longterm_whitelist(config=config, extra_whitelist=extra_whitelist)
    filename = Path(norm).name
    if filename in whitelist:
        return
    if LONGTERM_FILENAME_RE.match(filename) or LONGTERM_MOC_RE.match(filename):
        return

    from agentbrain.proactive_apply import BatchValidationError

    whitelist_str = " / ".join(sorted(whitelist))
    raise BatchValidationError(
        f"20_LongTerm/ 文件名不符合命名契约: {filename!r} (路径: {norm!r})。"
        f"允许格式: ^(FACT|ADR|PROJ)-\\d{{2}}-.+\\.md$ 或白名单 ({whitelist_str})"
    )


def _iter_vault_notes(profile_dir: Path) -> list[Path]:
    """扫描 profile 下所有非隐藏 Markdown 笔记（含 10_Working / 20_LongTerm / 30_Diary / 90_Archive）。

    活跃目录排在 90_Archive 之前，以便同名条目在 note_index 中优先解析到活跃笔记。
    """
    if not profile_dir.exists():
        return []
    active: list[Path] = []
    archived: list[Path] = []
    for p in sorted(profile_dir.rglob("*.md")):
        if p.is_symlink() or not p.is_file():
            continue
        rel_parts = p.relative_to(profile_dir).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        if rel_parts and rel_parts[0].lower() == "90_archive":
            archived.append(p)
        else:
            active.append(p)
    return active + archived


def _normalize_aliases(raw: Any) -> list[str]:
    """规范化 frontmatter.aliases 为去重后的非空字符串列表。"""
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else (list(raw) if isinstance(raw, list) else [])
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item is None:
            continue
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _collect_note_index(profile_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """收集名称映射（lower -> rel_path）以及展示名映射（lower -> 原始大小写名称）。"""
    index: dict[str, str] = {}
    display_map: dict[str, str] = {}
    for p in _iter_vault_notes(profile_dir):
        rel = p.relative_to(profile_dir).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm, _ = split_frontmatter(text)

        names: list[str] = [p.stem]
        fm_title = str(fm.get("title") or "").strip()
        if fm_title:
            names.append(fm_title)
        names.extend(_normalize_aliases(fm.get("aliases")))

        for name in names:
            clean = name.strip()
            if not clean:
                continue
            key = clean.lower()
            index.setdefault(key, rel)
            display_map.setdefault(key, clean)
    return index, display_map


def note_index(profile_dir: Path) -> dict[str, str]:
    """名称 -> rel_path。名称键统一 lower()，收录：文件名 stem、frontmatter title、aliases 全部值。"""
    index, _ = _collect_note_index(Path(profile_dir))
    return index


def _strip_inline_code(line: str) -> str:
    """把单行中的行内代码段（`...` / ``...``）替换为空格，避免其中的 [[...]] 被误判为链接。"""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            tick_len = j - i
            delim = "`" * tick_len
            close = line.find(delim, j)
            if close != -1:
                # 仅当闭合反引号长度恰好为 tick_len 时才算配对（CommonMark 规则）
                search_pos = j
                matched_end = -1
                while search_pos < n:
                    cand = line.find(delim, search_pos)
                    if cand == -1:
                        break
                    after = cand + tick_len
                    # 前后都不是额外的反引号才算精确长度匹配
                    prev_is_tick = cand > j and line[cand - 1] == "`"
                    next_is_tick = after < n and line[after] == "`"
                    if not prev_is_tick and not next_is_tick:
                        matched_end = after
                        break
                    search_pos = after
                if matched_end != -1:
                    out.append(" " * (matched_end - i))
                    i = matched_end
                    continue
            out.append(line[i:j])
            i = j
        else:
            out.append(line[i])
            i += 1
    return "".join(out)


def _iter_non_code_body_lines(text: str) -> list[tuple[int, str]]:
    """逐行遍历正文，跳过围栏代码块并剥离行内代码，返回 [(1-based 原文件行号, 清洗后的行), ...]。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    _, body = split_frontmatter(normalized)
    prefix_len = len(normalized) - len(body)
    body_start_line = normalized[:prefix_len].count("\n") + 1

    results: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for offset, raw_line in enumerate(body.splitlines()):
        line_no = body_start_line + offset
        m_fence = _FENCE_OPEN_RE.match(raw_line)
        if m_fence:
            marker = m_fence.group(1)
            ch = marker[0]
            mlen = len(marker)
            rest = raw_line[m_fence.end() :].strip()
            if not in_fence:
                # 反引号围栏的 info string 不能再包含反引号（CommonMark）
                if ch == "`" and "`" in rest:
                    pass
                else:
                    in_fence = True
                    fence_char = ch
                    fence_len = mlen
                    continue
            else:
                if ch == fence_char and mlen >= fence_len and rest == "":
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                    continue
        if in_fence:
            continue
        cleaned = _strip_inline_code(raw_line)
        results.append((line_no, cleaned))
    return results


def _resolve_profile_dir(config: Any) -> Path:
    if isinstance(config, Path):
        return config
    return Path(config.profile_dir)


def audit_links(config: Any) -> list[dict[str, Any]]:
    """扫描全库 Markdown 链接，返回所有悬空（无法解析到任何笔记）的链接清单。

    返回格式：
        [{"src": "20_LongTerm/...md", "line": 42, "target": "旧标题",
          "suggestion": ["最近似候选1", ...]}]
    """
    profile_dir = _resolve_profile_dir(config)
    index, display_map = _collect_note_index(profile_dir)
    all_keys = list(display_map.keys())

    dangling: list[dict[str, Any]] = []
    for p in _iter_vault_notes(profile_dir):
        rel = p.relative_to(profile_dir).as_posix()
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line_no, cleaned_line in _iter_non_code_body_lines(text):
            if not cleaned_line.strip():
                continue
            for lnk in extract_links(cleaned_line):
                target = lnk.dst_title.strip()
                if not target:
                    continue
                if target.lower() in index:
                    continue
                close_keys = difflib.get_close_matches(target.lower(), all_keys, n=3, cutoff=0.6)
                suggestions = [display_map[k] for k in close_keys]
                dangling.append(
                    {
                        "src": rel,
                        "line": line_no,
                        "target": target,
                        "suggestion": suggestions,
                    }
                )
    return dangling


def _sanitize_title_for_stem(title: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("-", str(title or "").strip()).strip().strip(".")
    return cleaned


_TYPE_PREFIX = {"fact": "FACT", "decision": "ADR", "project": "PROJ"}
_TYPE_SUBDIR = {"fact": "Facts", "decision": "Decisions", "project": "Projects"}


def normalize_note_title(profile_dir: Path, note_type: str, title: str) -> str:
    """把「只给标题、由服务端拼文件名」的写入规范成 20_LongTerm 命名契约允许的形式。

    仅对 fact / decision / project 生效：title 已带 ``<PREFIX>-NN-`` 前缀则原样返回，
    否则扫描目标目录已有最大编号，补成 ``<PREFIX>-NN-<title>``。
    用于 MCP ``memory_write`` 这类入口，避免自由标题直接落成不合规文件名
    （如 ``Facts/地图之外文章v3按六段新架构落盘.md``）。
    """
    nt = str(note_type or "").strip().lower()
    prefix = _TYPE_PREFIX.get(nt)
    if not prefix:
        return str(title or "").strip()

    raw = _sanitize_title_for_stem(title)
    if not raw:
        raise ValueError("title 不能为空")
    if re.match(rf"^{prefix}-\d{{2}}-.+", raw):
        return raw

    target_dir = Path(profile_dir) / "20_LongTerm" / _TYPE_SUBDIR[nt]
    max_seq = 0
    if target_dir.exists():
        for p in target_dir.glob(f"{prefix}-*.md"):
            m = re.match(rf"^{prefix}-(\d+)-", p.stem)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
    return f"{prefix}-{max_seq + 1:02d}-{raw}"


def _resolve_rename_target(profile_dir: Path, target: str) -> Path:
    """按 rel_path 或 title（stem / frontmatter title / aliases）定位目标笔记。"""
    raw = str(target or "").strip()
    if not raw:
        raise FileNotFoundError("目标笔记不能为空")

    norm_rel = raw.replace("\\", "/").lstrip("./")
    direct = (profile_dir / norm_rel).resolve()
    profile_root = profile_dir.resolve()
    if direct.is_relative_to(profile_root) and direct.exists() and direct.is_file():
        return direct
    if not norm_rel.lower().endswith(".md"):
        direct_md = (profile_dir / f"{norm_rel}.md").resolve()
        if direct_md.is_relative_to(profile_root) and direct_md.exists() and direct_md.is_file():
            return direct_md

    stem_key = raw[:-3].strip().lower() if raw.lower().endswith(".md") else raw.lower()
    idx = note_index(profile_dir)
    rel = idx.get(stem_key)
    if rel:
        found = (profile_dir / rel).resolve()
        if found.exists() and found.is_file():
            return found

    raise FileNotFoundError(f"找不到目标笔记: {target}")


def _split_frontmatter_raw(text: str) -> tuple[dict[str, Any], str, bool]:
    """分离 frontmatter dict 与正文，并返回原文件是否带有 frontmatter。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    has_fm = normalized.startswith("---\n") and (
        "\n---\n" in normalized[4:] or normalized.endswith("\n---")
    )
    fm, body = split_frontmatter(normalized)
    return fm, body, has_fm


def _render_note_with_frontmatter(fm: dict[str, Any], body: str) -> str:
    """以块格式序列化 frontmatter 并与正文拼接（UTF-8 LF）。"""
    dumped = yaml.safe_dump(
        fm,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).rstrip("\n")
    clean_body = body.replace("\r\n", "\n").replace("\r", "\n")
    if clean_body:
        if not clean_body.endswith("\n"):
            clean_body += "\n"
        return f"---\n{dumped}\n---\n{clean_body}"
    return f"---\n{dumped}\n---\n"


def _replace_wikilinks_in_line(
    line: str,
    old_names_lower: set[str],
    new_stem: str,
) -> tuple[str, list[tuple[str, str]]]:
    """在单行非代码区域中替换 [[旧名]] / [[旧名|X]] / [[旧名#锚点]] 的目标位。

    返回 (替换后的行, [(旧链接原文, 新链接原文), ...])。
    """
    changes: list[tuple[str, str]] = []

    # 先找出所有行内代码区间，避开它们
    code_ranges: list[tuple[int, int]] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            tick_len = j - i
            delim = "`" * tick_len
            search_pos = j
            matched_end = -1
            while search_pos < n:
                cand = line.find(delim, search_pos)
                if cand == -1:
                    break
                after = cand + tick_len
                prev_is_tick = cand > j and line[cand - 1] == "`"
                next_is_tick = after < n and line[after] == "`"
                if not prev_is_tick and not next_is_tick:
                    matched_end = after
                    break
                search_pos = after
            if matched_end != -1:
                code_ranges.append((i, matched_end))
                i = matched_end
                continue
            i = j
        else:
            i += 1

    def _in_code(pos: int) -> bool:
        return any(start <= pos < end for start, end in code_ranges)

    def _repl(m: re.Match[str]) -> str:
        if _in_code(m.start()):
            return m.group(0)
        bang = m.group(1)
        inner = m.group(2)

        # 拆出显示别名（|...）
        if "|" in inner:
            target_and_anchor, display_part = inner.split("|", 1)
            pipe_suffix = f"|{display_part}"
        else:
            target_and_anchor = inner
            pipe_suffix = ""

        # 拆出锚点（#...）
        if "#" in target_and_anchor:
            note_part, anchor_part = target_and_anchor.split("#", 1)
            anchor_suffix = f"#{anchor_part}"
        else:
            note_part = target_and_anchor
            anchor_suffix = ""

        raw_target = note_part.strip()
        if not raw_target:
            return m.group(0)

        # 兼容带路径前缀或 .md 后缀的写法
        dir_prefix = ""
        lookup_name = raw_target
        if "/" in lookup_name or "\\" in lookup_name:
            sep = "/" if "/" in lookup_name else "\\"
            idx_sep = lookup_name.rfind(sep)
            dir_prefix = lookup_name[: idx_sep + 1]
            lookup_name = lookup_name[idx_sep + 1 :]
        md_suffix = ""
        if lookup_name.lower().endswith(".md"):
            md_suffix = lookup_name[-3:]
            lookup_name = lookup_name[:-3]

        if lookup_name.lower() not in old_names_lower:
            return m.group(0)

        # 保留目标两侧原有空白（通常无空白）
        lead_ws = note_part[: len(note_part) - len(note_part.lstrip())]
        trail_ws = note_part[len(note_part.rstrip()) :]
        new_inner = f"{lead_ws}{dir_prefix}{new_stem}{md_suffix}{trail_ws}{anchor_suffix}{pipe_suffix}"
        replacement = f"{bang}[[{new_inner}]]"
        if replacement == m.group(0):
            return m.group(0)
        changes.append((m.group(0), replacement))
        return replacement

    new_line = _WIKILINK_SPAN_RE.sub(_repl, line)
    return new_line, changes


def _rewrite_body_links(
    text: str,
    old_names_lower: set[str],
    new_stem: str,
) -> tuple[str, list[dict[str, Any]]]:
    """在整篇文档正文中替换目标链接（跳过 frontmatter 与围栏/行内代码），返回 (新全文, 变更列表)。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    _, body = split_frontmatter(normalized)
    prefix_len = len(normalized) - len(body)
    prefix = normalized[:prefix_len]
    body_start_line = prefix.count("\n") + 1

    had_trailing_nl = body.endswith("\n")
    body_lines = body.splitlines()
    out_lines: list[str] = []
    replacements: list[dict[str, Any]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0

    for offset, raw_line in enumerate(body_lines):
        line_no = body_start_line + offset
        m_fence = _FENCE_OPEN_RE.match(raw_line)
        if m_fence:
            marker = m_fence.group(1)
            ch = marker[0]
            mlen = len(marker)
            rest = raw_line[m_fence.end() :].strip()
            if not in_fence:
                if not (ch == "`" and "`" in rest):
                    in_fence = True
                    fence_char = ch
                    fence_len = mlen
                    out_lines.append(raw_line)
                    continue
            else:
                if ch == fence_char and mlen >= fence_len and rest == "":
                    in_fence = False
                    fence_char = ""
                    fence_len = 0
                    out_lines.append(raw_line)
                    continue
        if in_fence:
            out_lines.append(raw_line)
            continue

        new_line, line_changes = _replace_wikilinks_in_line(raw_line, old_names_lower, new_stem)
        out_lines.append(new_line)
        for old_raw, new_raw in line_changes:
            replacements.append({"line": line_no, "old": old_raw, "new": new_raw})

    if not replacements:
        return text, []

    new_body = "\n".join(out_lines)
    if had_trailing_nl or (body and normalized.endswith("\n")):
        new_body += "\n"
    return prefix + new_body, replacements


def rename_note(
    config: Any,
    target: str,
    new_title: str,
    *,
    dry_run: bool = False,
    auto_reindex: bool = True,
) -> dict[str, Any]:
    """把一篇笔记改名并级联更新全库引用。

    步骤：
    1. 改文件名（原名带 FACT-NN-/ADR-NN-/PROJ-NN- 且新标题未带编号时沿用原编号）；
    2. 新标题写进 frontmatter.title；
    3. 把旧 title 和旧文件名 stem 追加进 frontmatter.aliases（块格式，去重，保留已有值）；
    4. 全库（10_Working + 20_LongTerm + 30_Diary + 90_Archive）替换
       [[旧名]] / [[旧名|X]] / [[旧名#锚点]] 目标位，显示别名和锚点原样保留。

    幂等：第二次执行同一命令为 no-op（零写入）。
    """
    profile_dir = _resolve_profile_dir(config)
    clean_new_title = _sanitize_title_for_stem(new_title)
    if not clean_new_title:
        raise ValueError("新标题不能为空")

    old_path = _resolve_rename_target(profile_dir, target)
    old_rel = old_path.relative_to(profile_dir).as_posix()
    old_stem = old_path.stem

    raw_text = old_path.read_text(encoding="utf-8")
    fm, body, _ = _split_frontmatter_raw(raw_text)
    old_fm_title = str(fm.get("title") or "").strip()

    # 计算新文件名 stem：若原名带 FACT-NN-/ADR-NN-/PROJ-NN- 前缀且新标题没带编号，沿用原编号
    m_old_prefix = LONGTERM_PREFIX_RE.match(old_stem)
    m_new_prefix = LONGTERM_PREFIX_RE.match(clean_new_title)
    if m_old_prefix and not m_new_prefix:
        new_stem = f"{m_old_prefix.group(1)}-{m_old_prefix.group(2)}-{clean_new_title}"
    else:
        new_stem = clean_new_title

    new_path = old_path.with_name(f"{new_stem}.md")
    new_rel = new_path.relative_to(profile_dir).as_posix()

    # 命名契约校验（20_LongTerm/ 下强制）
    validate_longterm_filename(new_rel, config=config)

    same_file = old_path == new_path
    case_only_rename = (not same_file) and (old_path.resolve() == new_path.resolve())
    if not same_file and not case_only_rename and new_path.exists():
        raise FileExistsError(f"目标文件已存在: {new_rel}")

    # 构建新 frontmatter：更新 title，追加旧 title 与旧 stem 到 aliases（去重）
    new_fm_title = str(new_title).strip()
    existing_aliases = _normalize_aliases(fm.get("aliases"))
    new_aliases = list(existing_aliases)
    if not same_file:
        for candidate_alias in (old_fm_title, old_stem):
            if (
                candidate_alias
                and candidate_alias != new_fm_title
                and candidate_alias != new_stem
                and candidate_alias not in new_aliases
            ):
                new_aliases.append(candidate_alias)
    elif old_fm_title and old_fm_title != new_fm_title and old_fm_title not in new_aliases:
        new_aliases.append(old_fm_title)

    fm_changed = False
    updated_fm = dict(fm)
    if old_fm_title != new_fm_title:
        updated_fm["title"] = new_fm_title
        fm_changed = True
    if new_aliases:
        raw_aliases = fm.get("aliases")
        if raw_aliases != new_aliases:
            updated_fm["aliases"] = new_aliases
            fm_changed = True

    # 待替换的旧名集合
    old_names_lower: set[str] = set()
    if not same_file:
        old_names_lower.add(old_stem.lower())
    if old_fm_title and old_fm_title.lower() != new_stem.lower() and (
        not same_file or old_fm_title.lower() != new_fm_title.lower()
    ):
        old_names_lower.add(old_fm_title.lower())
    # 不要把新 stem 自己放进旧名集合
    old_names_lower.discard(new_stem.lower())

    # 扫描全库查找需要替换的链接
    link_updates: list[dict[str, Any]] = []
    pending_writes: list[tuple[Path, str]] = []

    for note_path in _iter_vault_notes(profile_dir):
        if not old_names_lower:
            break
        rel = note_path.relative_to(profile_dir).as_posix()
        if note_path == old_path:
            # 目标文件自身若也有自链，会在下面统一处理
            continue
        try:
            content = note_path.read_text(encoding="utf-8")
        except OSError:
            continue
        rewritten, file_changes = _rewrite_body_links(content, old_names_lower, new_stem)
        if file_changes:
            for ch in file_changes:
                link_updates.append({"file": rel, **ch})
            pending_writes.append((note_path, rewritten))

    # 检查目标文件自身正文里的自链
    self_body = body
    if old_names_lower:
        self_rewritten_body, self_changes = _rewrite_body_links(
            _render_note_with_frontmatter(updated_fm, body) if (fm_changed or not same_file) else raw_text,
            old_names_lower,
            new_stem,
        )
        if self_changes:
            for ch in self_changes:
                link_updates.append({"file": new_rel, **ch})
            _, self_body, _ = _split_frontmatter_raw(self_rewritten_body)
            fm_changed = True  # 标记需要写目标文件

    file_renamed = not same_file
    target_needs_write = file_renamed or fm_changed
    no_op = (not target_needs_write) and (not link_updates)

    reindexed = False
    if not dry_run and not no_op:
        if target_needs_write:
            final_text = _render_note_with_frontmatter(updated_fm, self_body)
            if case_only_rename:
                _replace_with_retry(old_path, new_path)
                atomic_write_text(new_path, final_text)
            elif file_renamed:
                atomic_write_text(new_path, final_text)
                _unlink_with_retry(old_path)
            else:
                atomic_write_text(old_path, final_text)

        for path_to_write, new_content in pending_writes:
            atomic_write_text(path_to_write, new_content)

        if auto_reindex and hasattr(config, "broker") and hasattr(config, "memory"):
            from agentbrain.index import reindex

            reindex(config)
            reindexed = True

    return {
        "dry_run": bool(dry_run),
        "no_op": no_op,
        "old_path": old_rel,
        "new_path": new_rel,
        "old_stem": old_stem,
        "new_stem": new_stem,
        "old_title": old_fm_title,
        "new_title": new_fm_title,
        "aliases": new_aliases,
        "file_renamed": file_renamed,
        "link_updates": link_updates,
        "reindexed": reindexed,
    }


_MANAGED_START = "<!-- agentbrain:managed:start -->"
_MANAGED_END = "<!-- agentbrain:managed:end -->"


def upsert_page_section(page_path: Path, title: str, section_key: str, content: str) -> bool:
    """在已有大类页的受管块里就地插入/替换一个小节，返回是否有改动。

    用于「非必要不新增」：MCP ``memory_write`` 这类只给标题与正文的入口，
    命中已有大类页时把内容并成节，而不是另开一个 ``FACT-NN-`` 文件。
    """
    page_path = Path(page_path)
    original = page_path.read_text(encoding="utf-8")
    text = original.replace("\r\n", "\n")
    if _MANAGED_START not in text or _MANAGED_END not in text:
        raise ValueError(f"目标页缺少受管块，不能就地合并: {page_path.name}")

    start = text.index(_MANAGED_START) + len(_MANAGED_START)
    end = text.index(_MANAGED_END)
    head, body, tail = text[:start], text[start:end], text[end:]
    lines = body.split("\n")

    marker = f"<!-- section_key: {section_key} -->"
    block = f"### {title}\n{marker}\n\n{content.strip()}\n"

    idx = next((i for i, ln in enumerate(lines) if ln.strip() == marker), None)
    if idx is not None:
        h = idx
        while h >= 0 and not lines[h].startswith("### "):
            h -= 1
        if h < 0:
            raise ValueError(f"小节标记上方找不到标题行: {section_key}")
        e = idx + 1
        while e < len(lines) and not (lines[e].startswith("### ") or lines[e].startswith("## ")):
            e += 1
        lines[h:e] = block.split("\n")
    else:
        anchor = next((i for i, ln in enumerate(lines) if ln.strip() == "## 关联"), None)
        if anchor is None:
            lines.extend(["", *block.split("\n")])
        else:
            lines[anchor:anchor] = [*block.split("\n"), ""]

    updated = head + "\n".join(lines) + tail
    updated = re.sub(
        r"^updated:.*$",
        f"updated: '{date.today().isoformat()}'",
        updated,
        count=1,
        flags=re.M,
    )
    if updated == text:
        return False
    atomic_write_text(page_path, updated)
    return True
