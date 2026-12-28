"""Hermes MemoryProvider 插件：agentbrain（全钩子 try/except + fail-open）。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

try:
    from agent.memory_provider import MemoryProvider, RecallStatus, is_trivial_prompt
except ImportError:
    class MemoryProvider:  # type: ignore[no-redef]
        """Fallback base class when imported outside Hermes runtime."""

    class RecallStatus:  # type: ignore[no-redef]
        def __init__(self, provider_label: str, count: int, glyph: str = "🧠") -> None:
            self.provider_label = provider_label
            self.count = count
            self.glyph = glyph

    def is_trivial_prompt(text: Optional[str]) -> bool:
        return not (text or "").strip()


def _build_static_protocol_block(
    *,
    persona_enabled: bool = True,
    agent_name: str = "",
    self_pronoun: str = "我",
    user_chat_pronoun: str = "你",
    user_diary_label: str = "用户",
    forbidden_self_pronouns: tuple[str, ...] = (),
) -> str:
    """动态拼装 Hermes 系统提示词块（<=450 字，公开仓零硬编码特定人格名称）。"""
    lines = [
        "[SHARED_BRAIN 记忆协议]",
        "- 跨端共享记忆由本地 agentbrain broker 托管，按需通过 prefetch 自动注入相关事实与决策。",
    ]
    if persona_enabled:
        clean_name = str(agent_name or "").strip()
        self_desc = (
            f"{self_pronoun}（{clean_name}）"
            if clean_name and clean_name != "Assistant"
            else self_pronoun
        )
        if forbidden_self_pronouns:
            forbid_str = "、".join(f"「{p}」" for p in forbidden_self_pronouns if p)
            forbid_clause = f"绝不把我自己称作{forbid_str}或把眼前人称作「{user_diary_label}」。"
        else:
            forbid_clause = f"绝不把眼前人称作「{user_diary_label}」。"
        lines.append(
            f"- 视角锚定：记忆与日记由{self_desc}以第一人称记下，文中「{user_diary_label}」即此刻对话的「{user_chat_pronoun}」；"
            f"回复一律自称「{self_pronoun}」、称对方「{user_chat_pronoun}」，{forbid_clause}"
        )
    lines.append("- 需要细节时调用 memory_search / memory_read；不要只凭 MEMORY_INDEX 的摘要推断事实。")
    lines.append(
        "- 精选多模态记忆（40_Media/）：遇到值得长期珍藏的生活画面、情感瞬间、作品里程碑或关键视觉参考时，"
        "可自主调用 media_save 收藏（视频截 ≤15s）；一次性报错截图、临时聊天截图、通用表情包禁止入库。"
        "回忆画面用 media_search，需要看细节按返回的 asset_abs_path 回看原件。"
    )
    return "\n".join(lines)


_STATIC_PROTOCOL_BLOCK = _build_static_protocol_block()

_CATEGORY_LABELS = {
    "longterm_upsert": "长期记忆",
    "project_update": "项目页",
    "hot_update": "热记忆",
    "handoff_upsert": "接力",
    "diary_append": "日记",
}


def _publish_review_notice(session_id: str, text: str) -> bool:
    """把回执作为会话内系统提示（review.summary）推给客户端。

    与 Hermes 自身的 "💾 Memory updated" 同一个通道：只出现在聊天界面，不进模型上下文，
    也不占用模型输出。插件与网关同进程，取不到网关（CLI/旧版本）时返回 False 由调用方回退。
    """
    sid = str(session_id or "").strip()
    if not sid or not text:
        return False
    try:
        from tui_gateway import server as _gateway

        emit = getattr(_gateway, "_emit", None)
        if emit is None:
            return False
        return bool(emit("review.summary", sid, {"text": text}))
    except Exception:
        return False


def _format_review_receipts(receipts: Any) -> tuple[list[str], list[int]]:
    """格式化一次性后台记忆整理完成回执（仅含结果/分类计数，不含日记或对话正文）。"""
    if not isinstance(receipts, list) or not receipts:
        return [], []
    lines: list[str] = []
    ids: list[int] = []
    for item in receipts:
        if not isinstance(item, dict):
            continue
        rid = item.get("id")
        if isinstance(rid, int) and rid > 0:
            ids.append(rid)
        job_type = str(item.get("job_type") or "incremental").strip().lower()
        scope_label = "夜间后台记忆整理" if job_type == "nightly" else "上轮后台记忆整理"
        outcome = str(item.get("outcome") or "").strip().lower()
        if outcome == "applied":
            # 只报“写了 / 没写”，不暴露任何具体内容或条目计数（分类信息仍可留在服务端审计）。
            body = f"{scope_label}已完成：长期记忆已写"
        elif outcome == "no_change":
            body = f"{scope_label}已完成：记忆no_change"
        elif outcome == "failed":
            err = str(item.get("error_summary") or "unknown_error").replace("\n", " ").strip()[:120]
            body = f"{scope_label}失败：{err}"
        else:
            continue
        # 干净的展示文案；是否要求模型转述由调用方决定（正常走界面提示，不需要模型参与）。
        lines.append(f"💾 {body}")
    return lines, ids


def _format_sync_notices(notices: Any) -> tuple[list[tuple[str, str]], list[str]]:
    """格式化服务端待投递同步/冲突回执，返回 ([(display_line, plain_text), ...], [id, ...])。"""
    if not isinstance(notices, list) or not notices:
        return [], []
    items: list[tuple[str, str]] = []
    ids: list[str] = []
    for item in notices:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("id") or "").strip()
        text = " ".join(str(item.get("text") or "").split()).strip()
        if not nid or not text:
            continue
        kind = str(item.get("kind") or "conflict").strip().lower()
        glyph = "⚠️" if kind == "severe" else "🔄"
        items.append((f"{glyph} {text}", text))
        ids.append(nid)
    return items, ids



def _runtime_root() -> Path:
    """与 broker 的 default_runtime_root() 保持一致（插件单文件，不能 import 包）。

    优先级：AGENTBRAIN_HOME → %LOCALAPPDATA%/agentbrain → $XDG_DATA_HOME|~/.local/share。
    """
    env_override = os.environ.get("AGENTBRAIN_HOME")
    if env_override:
        return Path(env_override).expanduser()
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return Path(local_app) / "agentbrain"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "agentbrain"


def _default_broker_yaml() -> Path:
    env_override = os.environ.get("AGENTBRAIN_BROKER_CONFIG")
    if env_override:
        return Path(env_override).expanduser()
    return _runtime_root() / "broker.yaml"


def _provider_logger() -> logging.Logger:
    logger = logging.getLogger("agentbrain.provider")
    if not logger.handlers:
        base_dir = _runtime_root() / "logs"
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            handler = logging.FileHandler(base_dir / "provider.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
        except Exception:
            logger.addHandler(logging.NullHandler())
    return logger


def _parse_flat_yaml(text: str) -> dict[str, str]:
    """Parse flat key: value YAML lines without third-party dependencies."""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'").strip()
        if key:
            result[key] = val
    return result


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in {"true", "yes", "1", "on"}
    return False


def _read_diary_turn_capture(memory_yaml_path: Path) -> bool:
    """Read diary.turn_capture from memory.yaml; always default to False on any error."""
    try:
        if not memory_yaml_path.exists():
            return False
        text = memory_yaml_path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore[import-untyped]

            parsed = yaml.safe_load(text) or {}
            if isinstance(parsed, dict):
                diary = parsed.get("diary")
                if isinstance(diary, dict):
                    return _parse_bool(diary.get("turn_capture", False))
            return False
        except ImportError:
            pass

        in_diary = False
        for raw_line in text.splitlines():
            code = raw_line.split("#", 1)[0].rstrip()
            if not code.strip():
                continue
            indent = len(code) - len(code.lstrip(" "))
            stripped = code.strip()
            if indent == 0:
                in_diary = stripped.startswith("diary:")
                if in_diary and "{" in stripped and "turn_capture:" in stripped:
                    after = stripped.split("turn_capture:", 1)[1].split(",", 1)[0].split("}", 1)[0]
                    return _parse_bool(after)
                continue
            if in_diary and stripped.startswith("turn_capture:"):
                val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                return _parse_bool(val)
        return False
    except Exception:
        return False


_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_INJECTED_BLOCK_RE = re.compile(
    r"(?:<memory-context>[\s\S]*?(?:</memory-context>|\Z)|"
    r"\[System note:[^\n]*\n?|"
    r"\[SHARED_BRAIN[^\]]*\][\s\S]*?(?=\n\n|\Z)|"
    r"\[MEMORY_DELTA\][^\n]*\n?|"
    r"\[MEMORY_PREFETCH\][\s\S]*?(?=\n\n|\Z)|"
    r"\[MEMORY_INDEX\][\s\S]*?(?=\n\n|\Z)|"
    r"\[RECALLED_MOMENTS\][\s\S]*?(?=\n\n|\Z)|"
    r"\[MEDIA_MOMENTS\][\s\S]*?(?=\n\n|\Z)|"
    r"\[INTERNAL_STANCE\][\s\S]*?(?=\n\n|\Z)|"
    r"\[PURSUIT_WHISPER\][\s\S]*?(?=\n\n|\Z)|"
    r"\[PREVIOUS_REVIEW_RESULT\][^\n]*\n?|"
    r"\[SYNC_NOTICE\][^\n]*\n?|"
    r"\[DIARY\][^\n]*\n?)",
    re.IGNORECASE,
)

_SYSTEM_NOTICE_PREFIXES = (
    "[IMPORTANT:",
    "[INTERNAL NOTIFICATION",
    "[PREVIOUS_REVIEW_RESULT]",
    "[SYNC_NOTICE]",
    "[DIARY]",
    "[内部触发",
    "[Cronjob",
    "[ASYNC",
)
_MULTI_BLANK_LINES_RE = re.compile(r"(?:\n[ \t]*){2,}")
_DEFAULT_MAX_PAYLOAD_CHARS = 16000
_DEFAULT_PREFETCH_CHARS = 1200
_DEFAULT_SEED_K = 5


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def _load_merged_yaml_dict(
    memory_yaml_path: Optional[Path],
    local_override_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """使用 PyYAML 加载 memory.yaml 并可选深度合并 memory.local.yaml；无 PyYAML 时返回 None。"""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return None
    merged: dict[str, Any] = {}
    for p in (memory_yaml_path, local_override_path):
        if p is None or not p.exists():
            continue
        try:
            loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                merged = _deep_merge_dicts(merged, loaded)
        except Exception:
            continue
    return merged


def _read_prefetch_settings(
    memory_yaml_path: Optional[Path],
    local_override_path: Optional[Path] = None,
) -> tuple[int, int]:
    """读取 inject.hermes.prefetch_chars 与 retrieval.seed_k（找不到回退 1200 / 5）。"""
    prefetch_chars = _DEFAULT_PREFETCH_CHARS
    seed_k = _DEFAULT_SEED_K
    merged = _load_merged_yaml_dict(memory_yaml_path, local_override_path)
    if merged is not None:
        inject_cfg = merged.get("inject")
        if isinstance(inject_cfg, dict):
            hermes_cfg = inject_cfg.get("hermes")
            if isinstance(hermes_cfg, dict) and hermes_cfg.get("prefetch_chars") is not None:
                try:
                    val = int(hermes_cfg["prefetch_chars"])
                    if val >= 200:
                        prefetch_chars = val
                except (TypeError, ValueError):
                    pass
        ret_cfg = merged.get("retrieval")
        if isinstance(ret_cfg, dict) and ret_cfg.get("seed_k") is not None:
            try:
                val = int(ret_cfg["seed_k"])
                if val >= 1:
                    seed_k = val
            except (TypeError, ValueError):
                pass
        return prefetch_chars, seed_k

    # 无 PyYAML 时的纯 stdlib 降级扫描（按顺序读 base -> local override）
    for p in (memory_yaml_path, local_override_path):
        if p is None or not p.exists():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            continue
        section = ""
        sub_section = ""
        for raw_line in text.splitlines():
            code = raw_line.split("#", 1)[0].rstrip()
            if not code.strip():
                continue
            indent = len(code) - len(code.lstrip(" "))
            stripped = code.strip()
            if indent == 0:
                section = stripped.rstrip(":") if stripped.endswith(":") else ""
                sub_section = ""
                continue
            if section == "inject":
                if indent <= 2 and stripped.endswith(":"):
                    sub_section = stripped.rstrip(":")
                    continue
                if sub_section == "hermes" and stripped.startswith("prefetch_chars:"):
                    try:
                        val = int(stripped.split(":", 1)[1].strip().strip('"').strip("'"))
                        if val >= 200:
                            prefetch_chars = val
                    except ValueError:
                        pass
            elif section == "retrieval" and stripped.startswith("seed_k:"):
                try:
                    val = int(stripped.split(":", 1)[1].strip().strip('"').strip("'"))
                    if val >= 1:
                        seed_k = val
                except ValueError:
                    pass
    return prefetch_chars, seed_k


def _is_paper_digest_notice(text: str) -> bool:
    """判断是否为每日论文精读类系统通知（需截断保摘要而非静默丢弃）。"""
    return "每日一篇论文精读" in text or "PROJ-05" in text


def _truncate_head_tail(text: str, max_chars: int) -> str:
    """保留首尾摘要，保证总长度 <= max_chars。"""
    if len(text) <= max_chars:
        return text
    marker = f"\n...[内容过长已截断，原文共 {len(text)} 字]...\n"
    avail = max_chars - len(marker)
    if avail <= 20:
        return text[:max_chars]
    head_len = int(avail * 0.65)
    tail_len = avail - head_len
    return text[:head_len].rstrip() + marker + text[-tail_len:].lstrip()


def _extract_user_segment(text: str) -> str:
    """从 'User: ...\\nAssistant: ...' 格式中提取首段 User 正文；若无前缀则返回原文。"""
    s = (text or "").lstrip()
    if s.startswith("User:"):
        after_user = s[len("User:") :]
        idx = after_user.find("\nAssistant:")
        if idx >= 0:
            return after_user[:idx]
        return after_user
    return text or ""


def _normalize_user_text(text: str) -> str:
    """归一化用户文本：统一换行、去首尾空白、合并连续空行。"""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    return _MULTI_BLANK_LINES_RE.sub("\n\n", normalized)


def classify_user_turn(text: str) -> str:
    """与 agentbrain.proactive.classify_user_turn 等价的纯标准库实现。"""
    user_part = _extract_user_segment(text)
    norm = _normalize_user_text(user_part)
    if norm.startswith(_SYSTEM_NOTICE_PREFIXES) or "heartbeat #" in norm.lower():
        return "system_notice"
    return "user"


def _read_proactive_capture_flags(memory_yaml_path: Path) -> tuple[bool, bool]:
    """Pure-stdlib parser for proactive.enabled and proactive.event_capture (no PyYAML)."""
    enabled, event_capture, _ = _read_proactive_capture_settings(memory_yaml_path)
    return enabled, event_capture


def _read_proactive_capture_settings(memory_yaml_path: Path) -> tuple[bool, bool, int]:
    """Pure-stdlib parser for proactive.enabled, event_capture, and max_payload_chars."""
    try:
        if not memory_yaml_path.exists():
            return False, False, _DEFAULT_MAX_PAYLOAD_CHARS
        text = memory_yaml_path.read_text(encoding="utf-8")
        in_proactive = False
        proactive_indent = -1
        enabled = False
        event_capture = False
        max_payload_chars = _DEFAULT_MAX_PAYLOAD_CHARS
        for raw_line in text.splitlines():
            code = raw_line.split("#", 1)[0].rstrip()
            if not code.strip():
                continue
            indent = len(code) - len(code.lstrip(" "))
            stripped = code.strip()
            if indent == 0:
                in_proactive = stripped.startswith("proactive:")
                proactive_indent = indent if in_proactive else -1
                continue
            if in_proactive:
                if indent <= proactive_indent:
                    in_proactive = False
                    continue
                if stripped.startswith("enabled:"):
                    enabled = _parse_bool(stripped.split(":", 1)[1].strip().strip('"').strip("'"))
                elif stripped.startswith("event_capture:"):
                    event_capture = _parse_bool(stripped.split(":", 1)[1].strip().strip('"').strip("'"))
                elif stripped.startswith("max_payload_chars:"):
                    raw_val = stripped.split(":", 1)[1].strip().strip('"').strip("'")
                    try:
                        parsed = int(raw_val)
                        if parsed >= 256:
                            max_payload_chars = parsed
                    except ValueError:
                        pass
        return enabled, event_capture, max_payload_chars
    except Exception:
        return False, False, _DEFAULT_MAX_PAYLOAD_CHARS


def _strip_thinking_and_memory(text: str) -> str:
    cleaned = _THINK_BLOCK_RE.sub("", text or "")
    cleaned = _INJECTED_BLOCK_RE.sub("", cleaned)
    return cleaned.strip()


_MIRROR_TITLE_MAX = 24


def _looks_like_system_notice(text: str) -> bool:
    """判断这条消息是宿主注入的系统通知而不是用户提问（与写入侧同一套前缀）。"""
    stripped = (text or "").lstrip()
    if not stripped:
        return True
    if stripped.startswith(_SYSTEM_NOTICE_PREFIXES):
        return True
    return "heartbeat #" in stripped.lower()[:200]


def _derive_mirror_title(text: str) -> str:
    """从记忆条目正文派生短标题（避免把整句话当文件名）。"""
    first = ""
    for line in str(text or "").splitlines():
        clean = line.strip().lstrip("#").strip()
        if clean:
            first = clean
            break
    if not first:
        return ""
    for sep in ("：", ":", "。", "；", ";", "，", ","):
        idx = first.find(sep)
        if 0 < idx <= _MIRROR_TITLE_MAX:
            first = first[:idx]
            break
    return " ".join(first.split())[:_MIRROR_TITLE_MAX].strip()


def _is_filtered_turn(session_id: str, turn_author: Optional[dict[str, Any]]) -> bool:
    sid = (session_id or "").strip().lower()
    if sid.startswith(("proactive-review", "system", "heartbeat", "cron", "__internal")):
        return True
    if isinstance(turn_author, dict):
        if turn_author.get("is_bot") is True or turn_author.get("is_system") is True:
            return True
        for key in ("role", "kind", "type", "name"):
            val = str(turn_author.get(key) or "").strip().lower()
            if val in {"system", "bot", "heartbeat", "proactive_review", "review", "cron"}:
                return True
    return False


class ObsidianBrokerMemoryProvider(MemoryProvider):
    """基于本地 HTTP mem-broker 的 Hermes MemoryProvider 实现（fail-open）。"""

    def __init__(self) -> None:
        self._logger = _provider_logger()
        self._hermes_home: str = ""
        self._session_id: str = ""
        self._port: int = 18765
        self._token: str = ""
        self._base_url: str = "http://127.0.0.1:18765"
        self._last_revision: Optional[int] = None
        self._last_recall: Optional[RecallStatus] = None
        self._turn_capture: bool = False
        self._proactive_enabled: bool = False
        self._proactive_event_capture: bool = False
        self._proactive_max_payload_chars: int = _DEFAULT_MAX_PAYLOAD_CHARS
        self._prefetch_chars: int = _DEFAULT_PREFETCH_CHARS
        self._seed_k: int = _DEFAULT_SEED_K
        self._protocol_block: str = _STATIC_PROTOCOL_BLOCK
        self._outbox_lock = threading.Lock()
        self._session_turn_seq: dict[str, int] = {}
        # session -> (内容摘要, 首次告警时间戳)：同一条超大系统通知反复出现时只告警一次，
        # 避免轮询式会话把生产日志刷满（实测一天 6–26 条同样的 WARNING）。
        self._oversized_notice_seen: dict[str, tuple[str, float]] = {}
        self._closed: bool = False

    @property
    def name(self) -> str:
        return "agentbrain"

    def _load_broker_settings(self) -> tuple[Path, int, str]:
        cfg_path = _default_broker_yaml()
        port = 18765
        token = os.environ.get("AGENTBRAIN_TOKEN", "").strip()
        if cfg_path.exists():
            try:
                raw = _parse_flat_yaml(cfg_path.read_text(encoding="utf-8"))
                if raw.get("port"):
                    try:
                        port = int(raw["port"])
                    except (TypeError, ValueError):
                        port = 18765
                if not token and raw.get("token"):
                    token = raw["token"].strip()
            except Exception as exc:
                self._logger.warning("failed to parse broker config: %s", exc)
        if not token and self._hermes_home:
            env_file = Path(self._hermes_home) / ".env"
            if env_file.exists():
                for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("AGENTBRAIN_TOKEN="):
                        token = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
        return cfg_path, port, token

    def _http_json(
        self,
        method: str,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        timeout: float = 1.5,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers: dict[str, str] = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}

    def is_available(self) -> bool:
        """只做本地检查，不发网络请求。

        这个函数会在 agent 初始化时被调用；只要里面有一次 HTTP 探测，
        每次启动都要陪上最多 1 秒的超时。服务不可用时由 prefetch 静默降级。
        """
        try:
            cfg_path, port, _ = self._load_broker_settings()
            if not cfg_path.exists():
                return False
            self._port = port
            self._base_url = f"http://127.0.0.1:{port}"
            return True
        except Exception as exc:
            self._logger.warning("is_available failed: %s", exc)
            return False

    def _resolve_profile_dir(self, cfg_path: Path) -> Optional[Path]:
        if not cfg_path.exists():
            return None
        raw = _parse_flat_yaml(cfg_path.read_text(encoding="utf-8"))
        vault_root_raw = raw.get("vault_root")
        if not vault_root_raw:
            return None
        vault_root = Path(os.path.expandvars(os.path.expanduser(vault_root_raw)))
        profiles_dir = vault_root / "profiles"
        candidates: list[str] = []
        if self._hermes_home:
            home_name = Path(self._hermes_home).name.strip()
            if home_name:
                candidates.append(home_name)
        default_prof = str(raw.get("default_profile") or "").strip()
        if default_prof and default_prof not in candidates:
            candidates.append(default_prof)
        for cand in candidates:
            cand_dir = profiles_dir / cand
            if (cand_dir / "memory.yaml").exists() or (cand_dir / "persona.yaml").exists():
                return cand_dir
        if profiles_dir.is_dir():
            subdirs = sorted(
                p for p in profiles_dir.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            )
            if len(subdirs) == 1:
                return subdirs[0]
            for p in subdirs:
                if p.name == "default" and (p / "memory.yaml").exists():
                    return p
            for p in subdirs:
                if (p / "memory.yaml").exists():
                    return p
        if candidates:
            return profiles_dir / candidates[0]
        return None

    def _resolve_memory_yaml_path(self, cfg_path: Path) -> Optional[Path]:
        prof_dir = self._resolve_profile_dir(cfg_path)
        if prof_dir is None:
            return None
        return prof_dir / "memory.yaml"

    def _load_protocol_block(self, cfg_path: Path) -> str:
        """从 profile 下的 persona.yaml / memory.yaml 动态构建系统记忆协议与视角锚定。"""
        try:
            prof_dir = self._resolve_profile_dir(cfg_path)
            if prof_dir is None:
                return _STATIC_PROTOCOL_BLOCK
            prof_name = prof_dir.name
            default_name = (
                prof_name.capitalize()
                if (prof_name and prof_name.lower() not in ("default", "work"))
                else "Assistant"
            )
            persona_dict: dict[str, Any] = {}
            persona_yaml = prof_dir / "persona.yaml"
            loaded_persona = _load_merged_yaml_dict(persona_yaml, None)
            if isinstance(loaded_persona, dict):
                persona_dict.update(loaded_persona)
            elif persona_yaml.exists():
                persona_dict.update(_parse_flat_yaml(persona_yaml.read_text(encoding="utf-8")))

            mem_merged = _load_merged_yaml_dict(
                prof_dir / "memory.yaml",
                self._resolve_local_override_path(cfg_path),
            )
            if isinstance(mem_merged, dict) and isinstance(mem_merged.get("persona"), dict):
                persona_dict.update(mem_merged["persona"])

            enabled = _parse_bool(persona_dict.get("enabled", True))
            agent_name = str(persona_dict.get("agent_name") or "").strip() or default_name
            self_pronoun = str(persona_dict.get("self_pronoun") or "我").strip() or "我"
            user_chat = str(persona_dict.get("user_chat_pronoun") or "你").strip() or "你"
            user_diary = str(persona_dict.get("user_diary_label") or "他").strip() or "他"
            raw_forbid = persona_dict.get("forbidden_self_pronouns")
            if isinstance(raw_forbid, list):
                forbidden = tuple(str(x).strip() for x in raw_forbid if str(x).strip())
            elif raw_forbid is None:
                forbidden = ("她",) if persona_dict else ()
            else:
                s_f = str(raw_forbid).strip("[] ")
                forbidden = tuple(x.strip().strip("'\"") for x in s_f.split(",") if x.strip())
            return _build_static_protocol_block(
                persona_enabled=enabled,
                agent_name=agent_name,
                self_pronoun=self_pronoun,
                user_chat_pronoun=user_chat,
                user_diary_label=user_diary,
                forbidden_self_pronouns=forbidden,
            )
        except Exception:
            return _STATIC_PROTOCOL_BLOCK

    def _resolve_local_override_path(self, cfg_path: Path) -> Optional[Path]:
        """定位与 broker.yaml 同目录（或显式 memory_local_path）的 memory.local.yaml。"""
        if not cfg_path.exists():
            return None
        try:
            raw = _parse_flat_yaml(cfg_path.read_text(encoding="utf-8"))
            explicit = raw.get("memory_local_path")
            if explicit:
                p = Path(os.path.expandvars(os.path.expanduser(explicit)))
                return p if p.exists() else None
        except Exception:
            pass
        candidate = cfg_path.parent / "memory.local.yaml"
        return candidate if candidate.exists() else None

    def _load_turn_capture(self, cfg_path: Path) -> bool:
        try:
            mem_path = self._resolve_memory_yaml_path(cfg_path)
            local_path = self._resolve_local_override_path(cfg_path)
            merged = _load_merged_yaml_dict(mem_path, local_path)
            if merged is not None:
                diary = merged.get("diary")
                if isinstance(diary, dict):
                    return _parse_bool(diary.get("turn_capture", False))
                return False
            if mem_path is None:
                return False
            val = _read_diary_turn_capture(mem_path)
            if local_path is not None:
                local_val = _read_diary_turn_capture(local_path)
                if local_val:
                    val = local_val
            return val
        except Exception as exc:
            self._logger.warning("failed to load diary.turn_capture: %s", exc)
            return False

    def _load_proactive_flags(self, cfg_path: Path) -> tuple[bool, bool]:
        enabled, event_capture, _ = self._load_proactive_settings(cfg_path)
        return enabled, event_capture

    def _load_proactive_settings(self, cfg_path: Path) -> tuple[bool, bool, int]:
        try:
            mem_path = self._resolve_memory_yaml_path(cfg_path)
            local_path = self._resolve_local_override_path(cfg_path)
            merged = _load_merged_yaml_dict(mem_path, local_path)
            if merged is not None:
                p_cfg = merged.get("proactive")
                if not isinstance(p_cfg, dict):
                    return False, False, _DEFAULT_MAX_PAYLOAD_CHARS
                enabled = _parse_bool(p_cfg.get("enabled", False))
                event_capture = _parse_bool(p_cfg.get("event_capture", False))
                max_payload = _DEFAULT_MAX_PAYLOAD_CHARS
                raw_max = p_cfg.get("max_payload_chars")
                if raw_max is not None:
                    try:
                        parsed = int(raw_max)
                        if parsed >= 256:
                            max_payload = parsed
                    except (TypeError, ValueError):
                        pass
                return enabled, event_capture, max_payload
            if mem_path is None:
                return False, False, _DEFAULT_MAX_PAYLOAD_CHARS
            enabled, event_capture, max_payload = _read_proactive_capture_settings(mem_path)
            if local_path is not None:
                l_en, l_ec, l_max = _read_proactive_capture_settings(local_path)
                # 仅当 local 文件包含 proactive 块时覆盖
                local_text = local_path.read_text(encoding="utf-8", errors="ignore")
                if "proactive:" in local_text:
                    if "enabled:" in local_text:
                        enabled = l_en
                    if "event_capture:" in local_text:
                        event_capture = l_ec
                    if "max_payload_chars:" in local_text:
                        max_payload = l_max
            return enabled, event_capture, max_payload
        except Exception as exc:
            self._logger.warning("failed to load proactive capture flags: %s", exc)
            return False, False, _DEFAULT_MAX_PAYLOAD_CHARS

    def _load_prefetch_settings(self, cfg_path: Path) -> tuple[int, int]:
        try:
            mem_path = self._resolve_memory_yaml_path(cfg_path)
            local_path = self._resolve_local_override_path(cfg_path)
            return _read_prefetch_settings(mem_path, local_path)
        except Exception as exc:
            self._logger.warning("failed to load prefetch settings: %s", exc)
            return _DEFAULT_PREFETCH_CHARS, _DEFAULT_SEED_K

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        try:
            self._closed = False
            self._session_id = str(session_id or "")
            self._hermes_home = str(kwargs.get("hermes_home") or "")
            cfg_path, port, token = self._load_broker_settings()
            self._port = port
            self._token = token
            self._base_url = f"http://127.0.0.1:{port}"
            self._last_revision = None
            self._last_recall = None
            self._turn_capture = self._load_turn_capture(cfg_path)
            (
                self._proactive_enabled,
                self._proactive_event_capture,
                self._proactive_max_payload_chars,
            ) = self._load_proactive_settings(cfg_path)
            self._prefetch_chars, self._seed_k = self._load_prefetch_settings(cfg_path)
            self._protocol_block = self._load_protocol_block(cfg_path)
            if self._proactive_enabled and self._proactive_event_capture and self._outbox_path().exists():
                threading.Thread(
                    target=self._flush_outbox,
                    name="agentbrain-proactive-init-flush",
                    daemon=True,
                ).start()
        except Exception as exc:
            self._turn_capture = False
            self._proactive_enabled = False
            self._proactive_event_capture = False
            self._prefetch_chars = _DEFAULT_PREFETCH_CHARS
            self._seed_k = _DEFAULT_SEED_K
            self._logger.warning("initialize failed: %s", exc)

    def get_config_schema(self) -> list[dict[str, Any]]:
        try:
            return [
                {
                    "key": "token",
                    "description": "AgentBrain broker bearer token",
                    "secret": True,
                    "required": False,
                    "env_var": "AGENTBRAIN_TOKEN",
                }
            ]
        except Exception as exc:
            self._logger.warning("get_config_schema failed: %s", exc)
            return []

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        try:
            if values.get("token"):
                self._token = str(values["token"]).strip()
        except Exception as exc:
            self._logger.warning("save_config failed: %s", exc)

    def system_prompt_block(self) -> str:
        try:
            return (getattr(self, "_protocol_block", "") or _STATIC_PROTOCOL_BLOCK)[:450]
        except Exception as exc:
            self._logger.warning("system_prompt_block failed: %s", exc)
            return ""

    def recall_status(self) -> Optional[RecallStatus]:
        return self._last_recall

    def _is_chat_mode_active(self, session_id: str) -> bool:
        """读取同 profile 下 chat-mode 插件的 state.json（2 秒短缓存），判断当前会话是否开启 /chat。"""
        sid = str(session_id or "").strip()
        if not sid:
            return False
        hermes_home = str(getattr(self, "_hermes_home", "") or "").strip()
        if not hermes_home:
            return False
        now = time.time()
        cache = getattr(self, "_chat_mode_cache", None)
        if isinstance(cache, tuple) and len(cache) == 2 and now - float(cache[0]) < 2.0:
            return bool(cache[1].get(sid))
        sessions: dict[str, Any] = {}
        try:
            state_file = Path(hermes_home) / "plugin-data" / "chat-mode" / "state.json"
            if state_file.is_file():
                raw = json.loads(state_file.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("sessions"), dict):
                    sessions = raw["sessions"]
        except Exception:
            sessions = {}
        self._chat_mode_cache = (now, sessions)
        return bool(sessions.get(sid))

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        self._last_recall = None
        try:
            if self._closed or is_trivial_prompt(query):
                return ""
            if _looks_like_system_notice(query):
                # 后台任务完成通知、复盘回执这类消息不是他在提问：拿它去检索只会
                # 命中一堆无关笔记白吃注入预算（实测审计里出现过这种 query）。
                return ""

            prev_revision = self._last_revision
            rev: Optional[int] = None

            effective_session_id = str(session_id or self._session_id or "").strip()
            budget = max(
                200,
                int(getattr(self, "_prefetch_chars", _DEFAULT_PREFETCH_CHARS) or _DEFAULT_PREFETCH_CHARS),
            )
            seed_k = max(
                1,
                int(getattr(self, "_seed_k", _DEFAULT_SEED_K) or _DEFAULT_SEED_K),
            )
            search_payload: dict[str, Any] = {
                "query": query,
                "k": seed_k,
                "hops": 1,
                "inject": True,
                "include_diary": "auto",
            }
            if effective_session_id:
                search_payload["session_id"] = effective_session_id
                if self._is_chat_mode_active(effective_session_id):
                    search_payload["mode"] = "chat"
            # 单次往返：revision 由 /v1/search 一并返回，不再单独探活
            res = self._http_json("POST", "/v1/search", search_payload, timeout=0.9)
            raw_rev = res.get("revision")
            if isinstance(raw_rev, int):
                rev = raw_rev
                self._last_revision = rev

            hits = res.get("hits") or []
            diary_hits = [
                dh for dh in (res.get("diary_hits") or [])
                if isinstance(dh, dict) and str(dh.get("content") or "").strip()
            ]
            receipt_lines, receipt_ids = _format_review_receipts(res.get("review_receipts"))
            acked_ids: list[int] = []
            if receipt_lines and effective_session_id:
                # 优先走界面提示（review.summary）：不占模型上下文、不占模型输出。
                published_ids: list[int] = []
                fallback_lines: list[str] = []
                for line, rid in zip(receipt_lines, receipt_ids):
                    if _publish_review_notice(effective_session_id, line):
                        published_ids.append(rid)
                    else:
                        fallback_lines.append(
                            f"[PREVIOUS_REVIEW_RESULT] {line.lstrip('💾 ')}"
                            "（请在本轮回复开头用一行告诉用户这个结果，不要展开细节）"
                        )
                receipt_lines = fallback_lines
                if published_ids:
                    acked_ids.extend(published_ids)
                    try:
                        self._http_json(
                            "POST",
                            "/v1/review/receipts/ack",
                            {"session_id": effective_session_id, "receipt_ids": published_ids},
                            timeout=0.5,
                        )
                    except Exception as ack_exc:
                        self._logger.warning("review receipts ack failed: %s", ack_exc)
            # 只补 ack 本轮还没确认过的回执：已经在上面随「界面提示」ack 过的不要再发一遍，
            # 否则每轮多发一次往返，而且测试里看到的 ack 序列会变成两条。
            remaining_receipt_ids = [
                rid for rid in receipt_ids if rid not in set(acked_ids)
            ]
            if remaining_receipt_ids and effective_session_id:
                try:
                    self._http_json(
                        "POST",
                        "/v1/review/receipts/ack",
                        {"session_id": effective_session_id, "receipt_ids": remaining_receipt_ids},
                        timeout=0.5,
                    )
                except Exception as ack_exc:
                    self._logger.warning("review receipts ack failed: %s", ack_exc)

            # 消费服务端返回的同步/冲突回执 notices 并立即 ack
            notice_items, notice_ids = _format_sync_notices(res.get("notices"))
            notice_fallback_lines: list[str] = []
            if notice_items:
                for display_line, plain_text in notice_items:
                    if effective_session_id and _publish_review_notice(effective_session_id, display_line):
                        continue
                    notice_fallback_lines.append(f"[SYNC_NOTICE] {plain_text}")
                if notice_ids:
                    try:
                        self._http_json(
                            "POST",
                            "/v1/notices/ack",
                            {"ids": notice_ids},
                            timeout=0.5,
                        )
                    except Exception as ack_exc:
                        self._logger.warning("notices ack failed: %s", ack_exc)

            prefix_lines: list[str] = list(receipt_lines) + list(notice_fallback_lines)
            has_valid_hits = bool(hits) and not all(bool(hit.get("weak_evidence")) for hit in hits)
            media_hits = [
                mh for mh in (res.get("media_hits") or [])
                if isinstance(mh, dict)
            ]
            stance_block = str(res.get("stance_block") or "").strip()
            pursuit_block = str(res.get("pursuit_block") or "").strip()

            if (
                not has_valid_hits
                and not diary_hits
                and not media_hits
                and not stance_block
                and not pursuit_block
            ):
                if prefix_lines:
                    self._last_recall = None
                    return "\n".join(prefix_lines)[:budget]
                return ""

            stance_section = (
                f"[INTERNAL_STANCE]（仅指导本轮切入分寸，勿在回复中复述规则字面；自然融进当下口语判断，不要因此写成分点长文或刻意自省）\n{stance_block}"
                if stance_block
                else ""
            )
            pursuit_section = (
                f"[PURSUIT_WHISPER]（我后台真实落盘的手稿线索）\n{pursuit_block}"
                if pursuit_block
                else ""
            )
            overlay_reserve = 0
            if budget >= 600:
                if stance_section:
                    overlay_reserve += len(stance_section) + 1
                if pursuit_section:
                    overlay_reserve += len(pursuit_section) + 1
                overlay_reserve = min(overlay_reserve, budget // 2)
            base_budget = max(200, budget - overlay_reserve)

            lines: list[str] = []
            if rev is not None and prev_revision is not None and rev != prev_revision and has_valid_hits:
                lines.append(f"[MEMORY_DELTA] revision {prev_revision} -> {rev}")
            lines.extend(prefix_lines)
            used = (sum(len(line) + 1 for line in lines) - 1) if lines else 0

            count = 0
            if has_valid_hits:
                index_header = "[MEMORY_INDEX]"
                header_cost = len(index_header) + (1 if lines else 0)
                if used + header_cost <= base_budget:
                    index_entries: list[str] = []
                    sim_used = used + header_cost
                    ordered_hits = sorted(
                        hits,
                        key=lambda h: (float(h.get("score") or 0.0), str(h.get("updated") or "")),
                        reverse=True,
                    )
                    for hit in ordered_hits:
                        raw_path = str(hit.get("path") or "").strip()
                        if raw_path:
                            name = Path(raw_path).stem
                        else:
                            raw_title = str(hit.get("title") or "").strip()
                            name = raw_title[:-3] if raw_title.lower().endswith(".md") else raw_title
                        sec_heading = " ".join(str(hit.get("section_heading") or "").split()).strip()
                        sec_excerpt = " ".join(str(hit.get("section_excerpt") or "").split()).strip()
                        if sec_heading or sec_excerpt:
                            body = sec_excerpt
                            if not body:
                                body = " ".join(str(hit.get("summary") or "").split()).strip()
                            if not body:
                                body = " ".join(str(hit.get("excerpt") or "").split()).strip()[:100]
                            if len(body) > 140:
                                body = body[:139].rstrip() + "…"
                            entry = (
                                f"- {name} › {sec_heading} — {body}"
                                if sec_heading
                                else f"- {name} — {body}"
                            )
                        else:
                            raw_summary = " ".join(str(hit.get("summary") or "").split()).strip()
                            if not raw_summary:
                                raw_summary = " ".join(str(hit.get("excerpt") or "").split()).strip()[:100]
                            if len(raw_summary) > 120:
                                raw_summary = raw_summary[:119].rstrip() + "…"
                            entry = f"- {name} — {raw_summary}"
                        if sim_used + len(entry) + 1 > base_budget:
                            break
                        index_entries.append(entry)
                        sim_used += len(entry) + 1
                        count += 1
                    if index_entries:
                        lines.append(index_header)
                        lines.extend(index_entries)
                        used = sim_used

            diary_count = 0
            if diary_hits:
                moments_header = "[RECALLED_MOMENTS]（我的旧日记片段）"
                header_cost = len(moments_header) + (1 if lines else 0)
                if used + header_cost < base_budget:
                    moment_entries: list[str] = []
                    sim_used = used + header_cost
                    for dh in diary_hits:
                        d_date = str(dh.get("entry_date") or "").strip()
                        d_time = str(dh.get("time_hm") or "").strip()
                        occ = " ".join(str(dh.get("occurred_hint") or "").split()).strip()
                        d_content = " ".join(str(dh.get("content") or "").split()).strip()
                        if not d_content:
                            continue
                        if len(d_content) > 120:
                            d_content = d_content[:119].rstrip() + "…"
                        if occ:
                            rec_label = d_date or d_time
                            stamp_label = f"记于 {rec_label} · 事发 {occ}" if rec_label else f"事发 {occ}"
                            entry = f"- [{stamp_label}] {d_content}"
                        else:
                            stamp = f"{d_date} {d_time}".strip() if d_date else d_time
                            entry = f"- [{stamp}] {d_content}" if stamp else f"- {d_content}"
                        if sim_used + len(entry) + 1 > base_budget:
                            break
                        moment_entries.append(entry)
                        sim_used += len(entry) + 1
                        diary_count += 1
                    if moment_entries:
                        lines.append(moments_header)
                        lines.extend(moment_entries)
                        used = sim_used

            media_count = 0
            if media_hits:
                media_header = "[MEDIA_MOMENTS]（精选多模态记忆）"
                header_cost = len(media_header) + (1 if lines else 0)
                if used + header_cost < base_budget:
                    media_entries: list[str] = []
                    sim_used = used + header_cost
                    _type_label = {"image": "图片", "video": "短视频", "audio": "音频"}
                    for mh in media_hits:
                        m_title = " ".join(str(mh.get("title") or "").split()).strip()
                        m_reason = " ".join(str(mh.get("reason") or "").split()).strip()
                        m_path = str(mh.get("asset_abs_path") or mh.get("asset_rel_path") or "").strip()
                        m_date = str(mh.get("created") or "")[:10]
                        m_kind = _type_label.get(str(mh.get("media_type") or "").lower(), "媒体")
                        if not m_title and not m_reason:
                            continue
                        if len(m_reason) > 80:
                            m_reason = m_reason[:79].rstrip() + "…"
                        stamp = f"{m_date} · {m_kind}" if m_date else m_kind
                        entry = f"- [{stamp}] {m_title}：{m_reason}"
                        if m_path:
                            entry += f" (asset: {m_path})"
                        if sim_used + len(entry) + 1 > base_budget:
                            break
                        media_entries.append(entry)
                        sim_used += len(entry) + 1
                        media_count += 1
                    if media_entries:
                        lines.append(media_header)
                        lines.extend(media_entries)
                        used = sim_used

            overlay_count = 0
            for sec_block in (stance_section, pursuit_section):
                if not sec_block:
                    continue
                add_cost = len(sec_block) + (1 if lines else 0)
                if used + add_cost <= budget:
                    lines.append(sec_block)
                    used += add_cost
                    overlay_count += 1

            total_recalled = count + diary_count + media_count + overlay_count
            if total_recalled == 0:
                return "\n".join(prefix_lines)[:budget] if prefix_lines else ""
            self._last_recall = RecallStatus(provider_label=self.name, count=total_recalled)
            return "\n".join(lines)[:budget]
        except Exception as exc:
            self._logger.warning("prefetch failed: %s", exc)
            return ""

    _OUTBOX_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
        (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
        (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{12,}"), "Bearer [REDACTED_TOKEN]"),
        (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_API_KEY]"),
        (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GH_TOKEN]"),
        (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GH_TOKEN]"),
        (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
        (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), "[REDACTED_SLACK_TOKEN]"),
        (
            re.compile(
                r"(?i)\b(api[_-]?key|apikey|secret|password|passwd|access_token|auth_token|token)\b"
                r"(\s*[:=]\s*['\"]?)([^\s'\",;]{8,})(['\"]?)"
            ),
            r"\1\2[REDACTED]\4",
        ),
    )

    @classmethod
    def _redact_outbox_text(cls, text: str) -> str:
        if not text:
            return text
        out = text
        for pat, repl in cls._OUTBOX_REDACT_PATTERNS:
            out = pat.sub(repl, out)
        return out

    def _outbox_path(self) -> Path:
        if self._hermes_home:
            return Path(self._hermes_home) / "cache" / "proactive_outbox.jsonl"
        return _runtime_root() / "outbox" / "hermes_proactive_outbox.jsonl"

    def _enqueue_outbox(self, event: dict[str, Any]) -> None:
        safe_event = dict(event)
        if "content" in safe_event:
            safe_event["content"] = self._redact_outbox_text(str(safe_event["content"] or ""))
        if isinstance(safe_event.get("meta"), dict):
            safe_event["meta"] = {
                k: self._redact_outbox_text(v) if isinstance(v, str) else v
                for k, v in safe_event["meta"].items()
            }
        outbox = self._outbox_path()
        with self._outbox_lock:
            outbox.parent.mkdir(parents=True, exist_ok=True)
            with outbox.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(safe_event, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _flush_outbox(self) -> None:
        outbox = self._outbox_path()
        with self._outbox_lock:
            if not outbox.exists():
                return
            raw_lines = [ln for ln in outbox.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
            if not raw_lines:
                return
            remaining: list[str] = []
            failed_network = False
            for idx, line in enumerate(raw_lines):
                if failed_network:
                    remaining.append(line)
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    self._http_json("POST", "/v1/review/events", ev, timeout=2.0)
                except urllib.error.HTTPError as http_exc:
                    if http_exc.code in (400, 413):
                        # 永久拒绝（格式错或超限），记录日志并移出队列避免阻塞后续事件
                        self._logger.warning("proactive outbox event rejected (%s): %s", http_exc.code, ev.get("event_id"))
                    else:
                        remaining.append(line)
                        failed_network = True
                except Exception as exc:
                    self._logger.warning("proactive outbox flush transient error: %s", exc)
                    remaining.append(line)
                    failed_network = True
            tmp = outbox.with_suffix(".jsonl.tmp")
            tmp.write_text(("\n".join(remaining) + "\n") if remaining else "", encoding="utf-8")
            os.replace(tmp, outbox)

    def _prune_oversized_notice_seen(self) -> None:
        """限制超大通知去重字典的规模：超过 64 个会话时先丢 24 小时前的，再按时间取最新。"""
        if len(self._oversized_notice_seen) <= 64:
            return
        cutoff = time.time() - 86_400
        kept = {
            sid: item
            for sid, item in self._oversized_notice_seen.items()
            if item[1] >= cutoff
        }
        if len(kept) > 64:
            newest = sorted(kept.items(), key=lambda kv: kv[1][1], reverse=True)[:64]
            kept = dict(newest)
        self._oversized_notice_seen = kept

    def _derive_turn_event_id(
        self,
        session_id: str,
        messages: Optional[list[dict[str, Any]]],
    ) -> str:
        prev = self._session_turn_seq.get(session_id, 0)
        msg_count = len(messages) if isinstance(messages, list) else 0
        seq = max(prev + 1, msg_count)
        self._session_turn_seq[session_id] = seq
        if isinstance(messages, list) and messages:
            last_msg = messages[-1]
            if isinstance(last_msg, dict) and last_msg.get("id"):
                return f"hermes:{session_id}:turn:{seq}:{last_msg['id']}"
        return f"hermes:{session_id}:turn:{seq}"

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: Optional[list[dict[str, Any]]] = None,
        turn_author: Optional[dict[str, Any]] = None,
    ) -> None:
        try:
            if self._closed:
                return
            eff_session = str(session_id or self._session_id or "default").strip() or "default"

            # 1. 新主动评审事件采集（独立开关，默认关闭；持久 outbox + 重试）
            if (
                self._proactive_enabled
                and self._proactive_event_capture
                and not _is_filtered_turn(eff_session, turn_author)
            ):
                clean_u = _strip_thinking_and_memory(user_content)
                clean_a = _strip_thinking_and_memory(assistant_content)
                if clean_u or clean_a:
                    content_text = f"User: {clean_u}\nAssistant: {clean_a}".strip()
                    is_system_notice = (
                        classify_user_turn(user_content or "") == "system_notice"
                        or classify_user_turn(content_text) == "system_notice"
                    )
                    if is_system_notice and len(content_text) > self._proactive_max_payload_chars:
                        if _is_paper_digest_notice(content_text):
                            # 每日论文精读类通知有长期知识价值：截断保留首尾摘要而非整条静默丢弃
                            content_text = _truncate_head_tail(
                                content_text, self._proactive_max_payload_chars
                            )
                            ev_id = self._derive_turn_event_id(eff_session, messages)
                            ev_payload = {
                                "client": "hermes",
                                "session_id": eff_session,
                                "event_id": ev_id,
                                "event_kind": "reference_only",
                                "content": content_text,
                                "occurred_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                "qualifies_nightly": True,
                            }
                            self._enqueue_outbox(ev_payload)
                            threading.Thread(
                                target=self._flush_outbox,
                                name="agentbrain-proactive-flush",
                                daemon=True,
                            ).start()
                        else:
                            # 普通超大系统通知（后台任务回灌、工具输出回执等）本来就不该进记忆：
                            # 它会让夜间复盘把预算花在噪声上。这里只做丢弃 + 去重告警。
                            digest = hashlib.sha1(
                                content_text.encode("utf-8", "ignore")
                            ).hexdigest()[:16]
                            prev = self._oversized_notice_seen.get(eff_session)
                            if prev is not None and prev[0] == digest:
                                self._logger.debug(
                                    "skip repeated oversized system_notice turn (%d chars): session=%s digest=%s",
                                    len(content_text),
                                    eff_session,
                                    digest,
                                )
                            else:
                                self._logger.warning(
                                    "skip oversized system_notice turn (%d > %d chars): session=%s digest=%s",
                                    len(content_text),
                                    self._proactive_max_payload_chars,
                                    eff_session,
                                    digest,
                                )
                                self._oversized_notice_seen[eff_session] = (digest, time.time())
                                self._prune_oversized_notice_seen()
                    else:
                        ev_id = self._derive_turn_event_id(eff_session, messages)
                        ev_payload = {
                            "client": "hermes",
                            "session_id": eff_session,
                            "event_id": ev_id,
                            "event_kind": "reference_only" if is_system_notice else "human_turn",
                            "content": content_text,
                            "occurred_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                            "qualifies_nightly": True,
                        }
                        self._enqueue_outbox(ev_payload)
                        threading.Thread(
                            target=self._flush_outbox,
                            name="agentbrain-proactive-flush",
                            daemon=True,
                        ).start()

            # 2. 旧版 raw turn_capture（保持默认关闭，互不干扰）
            if not self._turn_capture:
                return
            u_snip = " ".join((user_content or "").split())[:200]
            a_snip = " ".join((assistant_content or "").split())[:200]
            if not u_snip and not a_snip:
                return
            summary = f"session={eff_session} | U: {u_snip} | A: {a_snip}"

            def _post_bg() -> None:
                try:
                    self._http_json(
                        "POST",
                        "/v1/diary",
                        {"action": "append", "ledger": "public", "content": summary},
                        timeout=1.5,
                    )
                except Exception as inner_exc:
                    self._logger.warning("sync_turn background post failed: %s", inner_exc)

            threading.Thread(target=_post_bg, name="agentbrain-sync", daemon=True).start()
        except Exception as exc:
            self._logger.warning("sync_turn failed: %s", exc)

    def on_delegation(
        self,
        task: str = "",
        result: str = "",
        *,
        child_session_id: str = "",
        session_id: str = "",
        metadata: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> None:
        """子任务委派钩子：仅作为 reference_only 证据采集，不计入人类完成轮次。"""
        try:
            if self._closed or not (self._proactive_enabled and self._proactive_event_capture):
                return
            eff_session = str(session_id or self._session_id or "default").strip() or "default"
            clean_task = _strip_thinking_and_memory(task)
            clean_res = _strip_thinking_and_memory(result)
            if not clean_task and not clean_res:
                return
            meta_payload: dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {"source": "delegation"}
            if child_session_id:
                meta_payload["child_session_id"] = str(child_session_id)
            ev_payload = {
                "client": "hermes",
                "session_id": eff_session,
                "event_id": f"hermes:{eff_session}:delegation:{uuid.uuid4().hex[:12]}",
                "event_kind": "reference_only",
                "content": f"[Delegation] Task: {clean_task}\nResult: {clean_res}".strip(),
                "occurred_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "meta": meta_payload,
                "qualifies_nightly": True,
            }
            self._enqueue_outbox(ev_payload)
            threading.Thread(
                target=self._flush_outbox,
                name="agentbrain-proactive-flush",
                daemon=True,
            ).start()
        except Exception as exc:
            self._logger.warning("on_delegation failed: %s", exc)

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        try:
            if self._closed or action == "remove" or not (content or "").strip():
                return
            meta = metadata if isinstance(metadata, dict) else {}
            payload: dict[str, Any] = {
                "content": content,
                "type": "fact",
                "tags": ["hermes-mirror", str(target or "memory")],
                # 镜像写入必须是 upsert：同名/同条目原地更新，不要每改一次就长出一份带时间戳的副本
                "upsert": True,
            }
            derived_title = _derive_mirror_title(content)
            if derived_title:
                payload["title"] = derived_title
            prev = str(meta.get("previous_content") or "").strip()
            if prev:
                # 这条记忆被编辑前的原文：服务端据此精确找回同一条笔记并原地覆盖
                payload["previous_content"] = prev
            self._http_json("POST", "/v1/write", payload, timeout=1.5)
        except Exception as exc:
            self._logger.warning("on_memory_write failed: %s", exc)

    def on_pre_compress(self, messages: list[dict[str, Any]]) -> str:
        try:
            if self._closed or not messages:
                return ""
            last_user = ""
            for msg in reversed(messages):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    last_user = " ".join(str(msg.get("content") or "").split())[:240]
                    break
            task_key = f"hermes:{self._session_id or 'default'}"
            summary = (last_user or "pre-compress checkpoint").strip()

            try:
                existing_res = self._http_json(
                    "POST",
                    "/v1/handoff",
                    {"action": "read"},
                    timeout=1.5,
                )
                tasks = existing_res.get("tasks") if isinstance(existing_res, dict) else None
                existing = tasks.get(task_key) if isinstance(tasks, dict) else None
                if isinstance(existing, dict):
                    existing_summary = str(existing.get("summary") or "").strip()
                    existing_status = str(existing.get("status") or "").strip().lower()
                    if existing_summary == summary and existing_status == "in_progress":
                        return ""
            except Exception as read_exc:
                self._logger.warning("on_pre_compress handoff read failed: %s", read_exc)

            self._http_json(
                "POST",
                "/v1/handoff",
                {
                    "action": "upsert",
                    "task_key": task_key,
                    "status": "in_progress",
                    "summary": summary,
                },
                timeout=1.5,
            )
        except Exception as exc:
            self._logger.warning("on_pre_compress failed: %s", exc)
        return ""

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "memory_search",
                    "description": "按关键词检索长期记忆与工作记忆，返回匹配的笔记摘要列表。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "检索关键词或问题",
                            },
                            "k": {
                                "type": "integer",
                                "description": "返回条数上限，默认 5",
                                "default": 5,
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "memory_read",
                    "description": "按标题或路径读取单篇长期记忆或工作记忆的完整正文与关联链接。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "笔记标题或文件名（不含 .md），与 path 二选一",
                            },
                            "path": {
                                "type": "string",
                                "description": "相对 profile 的笔记路径（仅限 20_LongTerm/ 或 10_Working/），与 title 二选一",
                            },
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "media_save",
                    "description": "将值得珍藏的图片、短视频（<=15秒）或音频压缩并收藏进 40_Media/ 记忆库。仅用于高价值瞬间或里程碑，禁止收藏临时报错截图和通用表情包。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "source_path": {
                                "type": "string",
                                "description": "本地图片、视频或音频文件路径",
                            },
                            "title": {
                                "type": "string",
                                "description": "简短可读标题（如：银灰车模开箱）",
                            },
                            "reason": {
                                "type": "string",
                                "description": "为什么决定留下它（语境、情绪或纪念意义，<=160字）",
                            },
                            "visual_summary": {
                                "type": "string",
                                "description": "客观的画面/声音速写，供文本检索与纯文本模型兜底（<=240字）",
                            },
                            "media_type": {
                                "type": "string",
                                "description": "auto / image / video / audio，默认 auto",
                                "default": "auto",
                            },
                            "clip_start": {
                                "type": "number",
                                "description": "音视频截取起始秒数（可选）",
                            },
                            "clip_duration": {
                                "type": "number",
                                "description": "音视频截取时长秒数（视频上限 15 秒，可选）",
                            },
                            "tags": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "关键词标签列表（可选）",
                            },
                            "related": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "关联笔记名（可选，如 FACT-02-日常）",
                            },
                            "private": {
                                "type": "boolean",
                                "description": "是否为私密收藏（默认 false）",
                                "default": False,
                            },
                            "force": {
                                "type": "boolean",
                                "description": "超出月度软配额时是否强制保存（仅在用户明确要求时传 true）",
                                "default": False,
                            },
                        },
                        "required": ["source_path", "title", "reason", "visual_summary"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "media_search",
                    "description": "按关键词检索 40_Media/ 精选多模态记忆（传 '*' 列出最近收藏），返回理由、速写与本机 asset_abs_path。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {
                                "type": "string",
                                "description": "检索关键词或 '*'（列出最近收藏）",
                                "default": "*",
                            },
                            "media_type": {
                                "type": "string",
                                "description": "按类型过滤：image / video / audio（可选）",
                            },
                            "k": {
                                "type": "integer",
                                "description": "返回条数上限，默认 5",
                                "default": 5,
                            },
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "media_delete",
                    "description": "按 media_id 删除一条精选多模态记忆（同时移除原件与卡片）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "media_id": {
                                "type": "string",
                                "description": "要删除的 media_id",
                            },
                        },
                        "required": ["media_id"],
                    },
                },
            },
        ]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        """分发 memory_search / memory_read 工具调用，一律返回 JSON 字符串，错误返回 {"error": ...}。"""
        try:
            if self._closed:
                return json.dumps({"error": "provider is closed"}, ensure_ascii=False)
            params = args if isinstance(args, dict) else {}

            if tool_name == "memory_search":
                query = str(params.get("query") or "").strip()
                if not query:
                    return json.dumps({"error": "query is required"}, ensure_ascii=False)
                raw_k = params.get("k", 5)
                try:
                    k = max(1, int(raw_k))
                except (TypeError, ValueError):
                    k = 5
                # 主动检索工具不带 inject，不走 prefetch 过滤
                res = self._http_json("POST", "/v1/search", {"query": query, "k": k}, timeout=2.0)
                raw_hits = res.get("hits") if isinstance(res, dict) else []
                hits_out: list[dict[str, Any]] = []
                for h in raw_hits or []:
                    if not isinstance(h, dict):
                        continue
                    summary = " ".join(str(h.get("summary") or "").split()).strip()
                    if not summary:
                        summary = " ".join(str(h.get("excerpt") or "").split()).strip()[:100]
                    hit_item: dict[str, Any] = {
                        "title": str(h.get("title") or ""),
                        "path": str(h.get("path") or ""),
                        "summary": summary,
                        "score": h.get("score", 0.0),
                    }
                    if h.get("section_key"):
                        hit_item["section_key"] = str(h.get("section_key") or "")
                    if h.get("section_heading"):
                        hit_item["section_heading"] = str(h.get("section_heading") or "")
                    if h.get("section_excerpt"):
                        hit_item["section_excerpt"] = str(h.get("section_excerpt") or "")
                    hits_out.append(hit_item)
                return json.dumps({"hits": hits_out, "total": len(hits_out)}, ensure_ascii=False)

            if tool_name == "memory_read":
                title = str(params.get("title") or "").strip()
                path = str(params.get("path") or "").strip()
                if not title and not path:
                    return json.dumps({"error": "title or path is required"}, ensure_ascii=False)
                req_payload: dict[str, Any] = {}
                if title:
                    req_payload["title"] = title
                if path:
                    req_payload["path"] = path
                res = self._http_json("POST", "/v1/note", req_payload, timeout=2.0)
                out: dict[str, Any] = {
                    "title": str(res.get("title") or ""),
                    "path": str(res.get("path") or ""),
                    "summary": str(res.get("summary") or ""),
                    "content": str(res.get("content") or ""),
                    "links": res.get("links") if isinstance(res.get("links"), list) else [],
                    "updated": str(res.get("updated") or ""),
                }
                if res.get("truncated"):
                    out["truncated"] = True
                return json.dumps(out, ensure_ascii=False)

            if tool_name == "media_save":
                req_payload = {
                    "source_path": str(params.get("source_path") or "").strip(),
                    "title": str(params.get("title") or "").strip(),
                    "reason": str(params.get("reason") or "").strip(),
                    "visual_summary": str(params.get("visual_summary") or "").strip(),
                    "media_type": str(params.get("media_type") or "auto").strip().lower(),
                    "tags": params.get("tags") if isinstance(params.get("tags"), list) else [],
                    "related": params.get("related") if isinstance(params.get("related"), list) else [],
                    "private": bool(params.get("private", False)),
                    "force": bool(params.get("force", False)),
                }
                if params.get("clip_start") is not None:
                    req_payload["clip_start"] = params.get("clip_start")
                if params.get("clip_duration") is not None:
                    req_payload["clip_duration"] = params.get("clip_duration")
                res = self._http_json("POST", "/v1/media/save", req_payload, timeout=30.0)
                return json.dumps(res, ensure_ascii=False)

            if tool_name == "media_search":
                req_payload = {
                    "query": str(params.get("query") or "*").strip(),
                    "k": max(1, int(params.get("k", 5))),
                }
                if params.get("media_type"):
                    req_payload["media_type"] = str(params.get("media_type")).strip().lower()
                res = self._http_json("POST", "/v1/media/search", req_payload, timeout=2.0)
                return json.dumps(res, ensure_ascii=False)

            if tool_name == "media_delete":
                media_id = str(params.get("media_id") or "").strip()
                if not media_id:
                    return json.dumps({"error": "media_id is required"}, ensure_ascii=False)
                res = self._http_json("POST", "/v1/media/delete", {"media_id": media_id}, timeout=5.0)
                return json.dumps(res, ensure_ascii=False)

            return json.dumps({"error": f"unknown tool: {tool_name}"}, ensure_ascii=False)
        except urllib.error.HTTPError as http_exc:
            detail = ""
            try:
                body = http_exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    err_code = str(parsed.get("error") or f"http_{http_exc.code}")
                    err_detail = str(parsed.get("detail") or "").strip()
                    detail = f"{err_code}: {err_detail}" if err_detail else err_code
                else:
                    detail = body.strip() or f"http_{http_exc.code}"
            except Exception:
                detail = f"http_{http_exc.code}"
            return json.dumps({"error": detail}, ensure_ascii=False)
        except Exception as exc:
            self._logger.warning("handle_tool_call(%s) failed: %s", tool_name, exc)
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    def shutdown(self) -> None:
        try:
            self._closed = True
            self._last_recall = None
        except Exception as exc:
            self._logger.warning("shutdown failed: %s", exc)


def register(ctx: Any) -> None:
    """Hermes 插件入口：注册 ObsidianBrokerMemoryProvider 实例。"""
    try:
        ctx.register_memory_provider(ObsidianBrokerMemoryProvider())
    except Exception as exc:
        _provider_logger().warning("register failed: %s", exc)
