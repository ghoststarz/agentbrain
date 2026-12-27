"""提示词资产加载器：支持 `<profile_dir>/prompts/<name>.md` 本地覆盖与包内 `prompt_assets/*.md` 变量渲染。

设计要点：
- **不缓存到进程启动时**：按 mtime+size 判断文件是否变化，改了 md 下一次复盘就生效，
  不必重启常驻 broker（提示词调优是高频动作，重启一次就是十几秒）。
- **两级查找**：传入 `config` 时优先读取 `<config.profile_dir>/prompts/<name>.md`，
  不存在则回退到包内通用模板 `prompt_assets/<name>.md`，并按 `PersonaConfig` 替换占位符。
- 文件缺失或为空时**明确报错**，不静默回退成空提示词——空提示词会让模型自由发挥写入内容。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from agentbrain.config import PersonaConfig

if TYPE_CHECKING:
    from agentbrain.config import AppConfig

PROMPT_DIR_NAME = "prompt_assets"


class PromptAssetError(RuntimeError):
    """提示词资产缺失或为空。"""


def prompt_dir() -> Path:
    """返回提示词目录（随 agentbrain 包分发）。"""
    return Path(__file__).resolve().parent / PROMPT_DIR_NAME


_CACHE: dict[str, tuple[float, int, str]] = {}
_SOUL_CACHE: dict[str, tuple[float, int, str]] = {}

_NEUTRAL_DEFAULT_PERSONA = PersonaConfig(
    enabled=True,
    agent_name="Assistant",
    self_pronoun="我",
    user_chat_pronoun="你",
    user_diary_label="用户",
    forbidden_self_pronouns=(),
)

_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _strip_yaml_frontmatter(text: str) -> str:
    """若首行是 ---，剥离 YAML frontmatter，只保留正文。"""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                return "\n".join(lines[idx + 1 :])
    return text


def load_soul(path: Path | str) -> str:
    """按 mtime+size 热读 SOUL.md 正文（剥离 YAML frontmatter）；缺失或为空明确报错。"""
    soul_path = Path(path)
    try:
        stat = soul_path.stat()
    except OSError as exc:
        raise PromptAssetError(f"SOUL 文件不存在: {soul_path}") from exc

    cache_key = str(soul_path.resolve())
    cached = _SOUL_CACHE.get(cache_key)
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]

    raw = soul_path.read_text(encoding="utf-8-sig")
    body = _strip_yaml_frontmatter(raw).strip()
    if not body:
        raise PromptAssetError(f"SOUL 文件为空: {soul_path}")
    _SOUL_CACHE[cache_key] = (stat.st_mtime, stat.st_size, body)
    return body


def _resolve_persona_for_prompt(config: AppConfig | None) -> PersonaConfig:
    if config is None:
        return _NEUTRAL_DEFAULT_PERSONA
    mem = getattr(config, "memory", None)
    persona = getattr(mem, "persona", None) if mem is not None else None
    if isinstance(persona, PersonaConfig):
        return persona
    return _NEUTRAL_DEFAULT_PERSONA


def _format_diary_examples_block(examples: tuple[str, ...]) -> str:
    if not examples:
        return ""
    lines = ["- 好的手感参考（不要照抄，只取这种具体、松弛的呼吸感）："]
    for item in examples:
        clean = str(item or "").strip()
        if not clean:
            continue
        if clean.startswith("- "):
            lines.append(f"  {clean}")
        else:
            lines.append(f"  - {clean}")
    return "\n".join(lines) if len(lines) > 1 else ""


def _render_prompt_template(template: str, persona: PersonaConfig) -> str:
    if "{{" not in template:
        return template

    whitelist_str = "、".join(f"`{name}`" for name in persona.entity_whitelist)
    examples_block = _format_diary_examples_block(persona.diary_style_examples)

    replacements = {
        "{{agent_name}}": persona.agent_name or "Assistant",
        "{{self_pronoun}}": persona.self_pronoun or "我",
        "{{user_chat_pronoun}}": persona.user_chat_pronoun or "你",
        "{{user_diary_label}}": persona.user_diary_label or "用户",
        "{{role_self_tag}}": persona.role_self_tag,
        "{{role_user_tag}}": persona.role_user_tag,
        "{{entity_whitelist}}": whitelist_str,
        "{{casual_channel_style}}": persona.casual_channel_style,
        "{{diary_examples_block}}": examples_block,
    }

    rendered = template
    for key, val in replacements.items():
        if key in rendered:
            rendered = rendered.replace(key, val)
    rendered = _MULTI_BLANK_RE.sub("\n\n", rendered).strip()
    return rendered


def _read_cached_prompt_file(path: Path, cache_key: str) -> str:
    try:
        stat = path.stat()
    except OSError as exc:
        raise PromptAssetError(f"提示词文件不存在: {path}") from exc

    cached = _CACHE.get(cache_key)
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]

    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise PromptAssetError(f"提示词文件为空: {path}")
    _CACHE[cache_key] = (stat.st_mtime, stat.st_size, text)
    return text


def load_prompt(name: str, config: AppConfig | None = None) -> str:
    """读取提示词正文并按 PersonaConfig 渲染占位符（支持 `<profile_dir>/prompts/<name>.md` 覆盖）。"""
    clean = str(name or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        raise PromptAssetError(f"非法提示词名: {name!r}")

    target_path: Path | None = None
    cache_key = clean

    if config is not None:
        profile_dir = getattr(config, "profile_dir", None)
        if isinstance(profile_dir, Path):
            override_path = profile_dir / "prompts" / f"{clean}.md"
            if override_path.is_file() and not override_path.is_symlink():
                target_path = override_path
                cache_key = f"override:{override_path.resolve()}"

    if target_path is None:
        target_path = prompt_dir() / f"{clean}.md"
        cache_key = f"pkg:{target_path.resolve()}"

    raw_template = _read_cached_prompt_file(target_path, cache_key)
    persona = _resolve_persona_for_prompt(config)
    return _render_prompt_template(raw_template, persona)


def list_prompts() -> list[str]:
    """列出可用提示词名（不含扩展名），便于诊断。"""
    directory = prompt_dir()
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.md"))
