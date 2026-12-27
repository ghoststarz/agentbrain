"""本地专注防打扰与域隔离判定（Focus Guard）：判断当前用户输入是否适合召回情景记忆与日常域笔记。"""

from __future__ import annotations

import re
from typing import Any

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
    "太累",
    "有点累",
    "心烦",
    "烦躁",
    "好烦",
    "烦死",
    "有点烦",
    "真烦",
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
    "最近怎么样",
    "在干嘛",
    "陪我",
    "聊会儿",
    "聊聊",
    "晚安",
    "早安",
    "吃了吗",
    "想你",
)

# 上下文跟随回忆词：仅在没有强工程/工作信号时作为生活破冰词，配工作信号时优先归 focused_work
_SOFT_MEMORY_CUES: tuple[str, ...] = ("还记得", "你记得", "记得吗", "上次", "以前")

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
_WORK_DOC_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:ADR|PROJ|FACT|ENTITY)-\d+\b",
    re.IGNORECASE,
)
_WORK_IMPERATIVE_RE = re.compile(
    r"(?:找出来|发我|改一下|查一下|核对一下|帮我改|帮我查|帮我跑|跑一下|提交一下|推上去)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，,。！？!?\n；;]+")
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
    if _WORK_DOC_ID_RE.search(text):
        return True
    if len(text) >= 16 and _NUMBERED_TASK_RE.search(text):
        return True
    lower = text.lower()
    for kw in DEFAULT_WORK_CJK_KEYWORDS:
        if kw in text:
            return True
    if _WORK_IMPERATIVE_RE.search(text) and any(
        hint in text for hint in ("文档", "笔记", "文件", "代码", "记录", "结论", "清单", "方案", "版本", "日志", "路径")
    ):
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


def _extract_personal_clauses(
    raw: str,
    all_cues: tuple[str, ...],
) -> str:
    """混合句句级抽取：按标点切子句，仅保留命中生活/情绪 cue 的子句去查日记，避免工作关键词把检索拉歪。"""
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(raw) if c.strip()]
    matched: list[str] = []
    for cl in clauses:
        cl_lower = cl.lower()
        if any(cue.strip() and cue.strip().lower() in cl_lower for cue in all_cues):
            matched.append(cl)
    if matched:
        return " ".join(matched)
    return raw.strip()


def evaluate_diary_recall(
    query: str,
    *,
    channel: str = "",
    mode: str = "",
    client_can_casual: bool = True,
    config: AppConfig | None = None,
) -> tuple[bool, str, str, int | None]:
    """判定当前对话是否适合召回情景记忆，并返回 `(allowed, reason, effective_query, max_k_override)`。

    对同时含强工作信号与生活/情绪破冰词的混合句（例如「把网关重启一下，我有点心累」）：
    放行但只用命中生活 cue 的子句作为 `effective_query`，且将上限压到 2 条，避免工作词把日记检索拉偏。
    """
    mode_lower = str(mode or "").strip().lower()
    channel_lower = str(channel or "").strip().lower()
    raw = str(query or "")
    stripped = raw.strip()
    stripped_lower = stripped.lower()

    # 1. 系统/策略屏蔽
    if not client_can_casual:
        return False, "system_or_policy", stripped, None
    if mode_lower in _SYSTEM_MODES:
        return False, "system_or_policy", stripped, None
    if any(stripped_lower.startswith(prefix) for prefix in _SYSTEM_PREFIXES):
        return False, "system_or_policy", stripped, None

    # 纯空白、仅含标点或超短功能性确认词
    if not stripped or not _MEANINGFUL_CHAR_RE.search(stripped):
        return False, "trivial", stripped, None
    if stripped_lower.strip("。！？!?,.， ") in _TRIVIAL_WORDS:
        return False, "trivial", stripped, None

    # 读取可选配置扩展词
    extra_cues: tuple[str, ...] = ()
    extra_work: tuple[str, ...] = ()
    if config is not None:
        ret = getattr(config.memory, "retrieval", None)
        if ret is not None:
            extra_cues = tuple(getattr(ret, "focus_personal_cues", ()) or ())
            extra_work = tuple(getattr(ret, "focus_work_keywords", ()) or ())

    all_cues = DEFAULT_PERSONAL_CUES + extra_cues
    hit_personal = any(cue.strip() and cue.strip().lower() in stripped_lower for cue in all_cues)
    has_work = _has_strong_work_signal(raw, extra_keywords=extra_work)

    # 2. 显式放松通道（代码块/堆栈或无个人情绪子句的纯强工程请求照样切入专注工作）
    if mode_lower == "chat" or channel_lower in _CASUAL_CHANNELS:
        if _has_code_or_traceback(raw):
            return False, "casual_code_override", stripped, None
        if has_work and not hit_personal:
            return False, "focused_work", stripped, None
        if hit_personal and has_work:
            eff_q = _extract_personal_clauses(raw, all_cues)
            return True, "personal_cue", eff_q, 2
        return True, "casual_channel", stripped, None

    # 3. 强生活/情绪破冰词（混合句走句级抽取 + 上限 2 条）
    if hit_personal:
        if has_work:
            eff_q = _extract_personal_clauses(raw, all_cues)
            return True, "personal_cue", eff_q, 2
        return True, "personal_cue", stripped, None

    # 4. 强工作信号（即使含「还记得 / 记得吗 / 上次」也优先判定为 focused_work）
    if has_work:
        return False, "focused_work", stripped, None

    # 4b. 上下文跟随回忆词（无强工作信号时归类为 personal_cue）
    for cue in _SOFT_MEMORY_CUES:
        if cue in stripped_lower:
            return True, "personal_cue", stripped, None

    # 5. 其余普通日常对话
    return True, "normal_chat", stripped, None


def resolve_domain_filter(
    query: str,
    *,
    channel: str = "",
    mode: str = "",
    client_can_casual: bool = True,
    config: AppConfig | None = None,
) -> dict[str, Any]:
    """统一输出本轮检索的专注工作态与域过滤策略。"""
    allow_diary, diary_reason, effective_diary_query, max_diary_k = evaluate_diary_recall(
        query,
        channel=channel,
        mode=mode,
        client_can_casual=client_can_casual,
        config=config,
    )
    is_focused_work = diary_reason in ("focused_work", "casual_code_override")
    if not is_focused_work and not client_can_casual and diary_reason == "system_or_policy":
        raw = str(query or "")
        extra_work: tuple[str, ...] = ()
        if config is not None:
            ret = getattr(config.memory, "retrieval", None)
            if ret is not None:
                extra_work = tuple(getattr(ret, "focus_work_keywords", ()) or ())
        if _has_code_or_traceback(raw) or _has_strong_work_signal(raw, extra_keywords=extra_work):
            is_focused_work = True

    exclude_domains: frozenset[str] = frozenset({"daily"}) if is_focused_work else frozenset()
    return {
        "focused_work": is_focused_work,
        "exclude_domains": exclude_domains,
        "allow_diary": allow_diary,
        "diary_reason": diary_reason,
        "effective_diary_query": effective_diary_query,
        "max_diary_k": max_diary_k,
    }


def should_recall_diary(
    query: str,
    *,
    channel: str = "",
    mode: str = "",
    client_can_casual: bool = True,
    config: AppConfig | None = None,
) -> tuple[bool, str]:
    """4 步短路判定当前对话是否适合召回情景记忆（日记），向后兼容二元组返回。"""
    allowed, reason, _eff_q, _cap = evaluate_diary_recall(
        query,
        channel=channel,
        mode=mode,
        client_can_casual=client_can_casual,
        config=config,
    )
    return allowed, reason
