"""本地专注防打扰开关（Focus Guard）：判断当前用户输入是否适合召回情景记忆（日记）。"""

from __future__ import annotations

import re

from agentbrain.config import AppConfig

_SYSTEM_MODES = frozenset({"cron", "heartbeat", "subagent", "system_notice"})
_CASUAL_CHANNELS = frozenset({"qq", "weixin", "autonomous"})

_SYSTEM_PREFIXES = (
    "[important",
    "[internal",
    "[cronjob",
    "[async",
    "[previous_review_result]",
    "heartbeat #",
)

_TRIVIAL_WORDS = frozenset({
    "继续", "好的", "好", "嗯", "嗯嗯", "行", "可以", "收到", "明白", "谢谢", "ok", "yes", "no", "好吧",
})

DEFAULT_PERSONAL_CUES: tuple[str, ...] = (
    "累了",
    "好累",
    "心累",
    "烦",
    "难过",
    "开心",
    "高兴",
    "好消息",
    "焦虑",
    "失眠",
    "睡不着",
    "心情",
    "想起",
    "那天",
    "还记得",
    "你记得",
    "最近怎么样",
    "在干嘛",
    "陪我",
    "聊会儿",
    "聊聊",
    "车模",
    "薄荷",
    "玻璃罐",
    "白石子",
    "星图",
    "小屋",
    "收音机",
    "风衣",
    "盒子",
    "晚安",
    "早安",
    "吃了吗",
    "想你",
)

# 弱回忆时间词：仅在没有强工程信号时作为破冰词
_SOFT_MEMORY_CUES: tuple[str, ...] = ("上次", "以前")

DEFAULT_WORK_CJK_KEYWORDS: tuple[str, ...] = (
    "重构",
    "修复",
    "修掉",
    "修个",
    "报错",
    "编译",
    "部署",
    "审查",
    "单测",
    "测试",
    "脚本",
    "接口",
    "端口",
    "进程",
    "数据库",
    "讲稿",
    "汇报",
    "简历",
    "论文",
    "重跑",
    "体检",
    "小节",
    "网关",
    "同步",
    "注入",
    "插件",
    "配置",
)

_NUMBERED_TASK_RE = re.compile(r"(?:^|\s)1[、.．)]\s*\S+.*?(?:\s|；)2[、.．)]\s*\S+")
_TRACEBACK_FULL_RE = re.compile(r"Traceback\s*\(most recent call last\)", re.IGNORECASE)
_STACK_ERROR_RE = re.compile(
    r"\b(?:Traceback|AssertionError|TypeError|ValueError|KeyError|AttributeError|RuntimeError|SyntaxError)\b"
    r"|\bException:"
)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s]+")
_UNIX_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9:/])/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8}\b"
)
_CODE_EXT_RE = re.compile(
    r"(?<!\S)[^\s]*\.(?:py|ts|js|tsx|jsx|json|yaml|yml|md|ps1|sql)\b"
    r"|\.(?:py|ts|js|tsx|jsx|json|yaml|yml|md|ps1|sql)\b",
    re.IGNORECASE,
)
_WORK_ASCII_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:pytest|sqlite|ppt|bug|agentbrain|hermes|obsidian|taptap|handoff|section_key)(?![A-Za-z0-9_])"
    r"|(?:^|[\s(`\"'])(?:git|pip|npm|pnpm|curl|select|update|def|class|import)\s+",
    re.IGNORECASE,
)
_MEANINGFUL_CHAR_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbfA-Za-z0-9]")


def _has_code_or_traceback(text: str) -> bool:
    return "```" in text or bool(_TRACEBACK_FULL_RE.search(text))


def _has_strong_work_signal(text: str, extra_keywords: tuple[str, ...] = ()) -> bool:
    if "```" in text:
        return True
    if _STACK_ERROR_RE.search(text):
        return True
    if _WIN_PATH_RE.search(text) or _UNIX_FILE_PATH_RE.search(text):
        return True
    if _CODE_EXT_RE.search(text):
        return True
    if _WORK_ASCII_RE.search(text):
        return True
    if len(text) >= 16 and _NUMBERED_TASK_RE.search(text):
        return True
    lower = text.lower()
    for kw in DEFAULT_WORK_CJK_KEYWORDS:
        if kw in text:
            return True
    for kw in extra_keywords:
        clean = kw.strip()
        if not clean:
            continue
        if clean.isascii():
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(clean)}(?![A-Za-z0-9_])", text, re.IGNORECASE):
                return True
        elif clean.lower() in lower:
            return True
    return False


def should_recall_diary(
    query: str,
    *,
    channel: str = "",
    mode: str = "",
    client_can_casual: bool = True,
    config: AppConfig | None = None,
) -> tuple[bool, str]:
    """4 步短路判定当前对话是否适合召回情景记忆（日记）。

    返回 `(should_recall, reason)`：
    - `system_or_policy`: 客户端禁用闲聊、系统模式或系统通知前缀；
    - `trivial`: 空白或仅含标点无实质内容；
    - `casual_code_override` / `casual_channel`: 显式闲聊通道（遇代码块/堆栈仍降噪屏蔽）；
    - `personal_cue`: 命中生活/情绪/回忆破冰词；
    - `focused_work`: 命中强工作/工程信号；
    - `normal_chat`: 其余普通日常对话。
    """
    mode_lower = str(mode or "").strip().lower()
    channel_lower = str(channel or "").strip().lower()
    raw = str(query or "")
    stripped = raw.strip()
    stripped_lower = stripped.lower()

    # 1. 系统/策略屏蔽
    if not client_can_casual:
        return False, "system_or_policy"
    if mode_lower in _SYSTEM_MODES:
        return False, "system_or_policy"
    if any(stripped_lower.startswith(prefix) for prefix in _SYSTEM_PREFIXES):
        return False, "system_or_policy"

    # 纯空白、仅含标点或超短功能性确认词
    if not stripped or not _MEANINGFUL_CHAR_RE.search(stripped):
        return False, "trivial"
    if stripped_lower.strip("。！？!?,.， ") in _TRIVIAL_WORDS:
        return False, "trivial"

    # 2. 显式放松通道
    if mode_lower == "chat" or channel_lower in _CASUAL_CHANNELS:
        if _has_code_or_traceback(raw):
            return False, "casual_code_override"
        return True, "casual_channel"

    # 读取可选配置扩展词
    extra_cues: tuple[str, ...] = ()
    extra_work: tuple[str, ...] = ()
    if config is not None:
        ret = getattr(config.memory, "retrieval", None)
        if ret is not None:
            extra_cues = tuple(getattr(ret, "focus_personal_cues", ()) or ())
            extra_work = tuple(getattr(ret, "focus_work_keywords", ()) or ())

    # 3. 强生活/情绪/回忆破冰词（始终优先放行）
    all_cues = DEFAULT_PERSONAL_CUES + extra_cues
    for cue in all_cues:
        clean_cue = cue.strip()
        if clean_cue and clean_cue.lower() in stripped_lower:
            return True, "personal_cue"

    # 4. 强工作信号
    if _has_strong_work_signal(raw, extra_keywords=extra_work):
        return False, "focused_work"

    # 4b. 弱回忆时间词（无强工作信号时归类为 personal_cue）
    for cue in _SOFT_MEMORY_CUES:
        if cue in stripped_lower:
            return True, "personal_cue"

    # 5. 其余普通日常对话
    return True, "normal_chat"
