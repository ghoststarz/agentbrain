"""凭证脱敏与不可信输入隔离工具（用于持久化前与模型网络请求前）。"""

from __future__ import annotations

import re

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{12,}"),
        "Bearer [REDACTED_TOKEN]",
    ),
    (
        re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_GH_TOKEN]",
    ),
    (
        re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
        "[REDACTED_GH_TOKEN]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
    (
        re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
        "[REDACTED_SLACK_TOKEN]",
    ),
    (
        re.compile(r"AIza[0-9A-Za-z\-_]{30,}"),
        "[REDACTED_GOOGLE_API_KEY]",
    ),
    (
        re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
        "[REDACTED_JWT]",
    ),
    (
        re.compile(r"((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://)[^:\s]+:[^@\s]+@"),
        r"\1[REDACTED_CREDENTIALS]@",
    ),
    (
        re.compile(r"(?i)\bCookie\s*:\s*[^\r\n]{16,}"),
        "Cookie: [REDACTED_COOKIE]",
    ),
    (
        re.compile(
            r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
        ),
        "[REDACTED_ID_CARD]",
    ),
    (
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
        "[REDACTED_PHONE]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|apikey|secret|password|passwd|access_token|auth_token|token)\b"
            r"(\s*[:=]\s*['\"]?)([^\s'\",;]{8,})(['\"]?)"
        ),
        r"\1\2[REDACTED]\4",
    ),
)

_UNTRUSTED_EVIDENCE_TAG_RE = re.compile(r"<(\s*/?\s*untrusted_evidence\b[^>]*)>", re.IGNORECASE)


def escape_untrusted_evidence(text: str) -> str:
    """转义文本中的 <untrusted_evidence> 与 </untrusted_evidence> 标签，防止闭合逃逸注入。"""
    if not text:
        return text
    return _UNTRUSTED_EVIDENCE_TAG_RE.sub(lambda m: f"&lt;{m.group(1)}&gt;", text)


def redact_secrets(text: str) -> str:
    """尽最大努力脱敏可识别的凭证模式（不保证覆盖任意自定义秘密）。"""
    if not text:
        return text
    result = text
    for pattern, replacement in _REDACTION_PATTERNS:
        result = pattern.sub(replacement, result)
    return result
