"""鉴权与访问控制模块：Bearer token -> sha256 -> client_id -> domain，失败即拒。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentbrain.config import AppConfig, default_runtime_root

_TOKENS_CACHE_LOCK = threading.Lock()
_TOKENS_CACHE: dict[Path, tuple[int, int, dict[str, str]]] = {}
_TOKENS_CACHE_MAX_ENTRIES = 64


def clear_tokens_cache() -> None:
    """清空 tokens.json 内存缓存（主要用于测试或强制重载）。"""
    with _TOKENS_CACHE_LOCK:
        _TOKENS_CACHE.clear()


def default_tokens_path() -> Path:
    """获取默认的 tokens.json 路径（支持 AGENTBRAIN_TOKENS_PATH 环境变量覆盖）。"""
    env_override = os.environ.get("AGENTBRAIN_TOKENS_PATH")
    if env_override:
        return Path(env_override).expanduser()
    return default_runtime_root() / "tokens.json"


def display_client_id(client_id: str) -> str:
    """将内部鉴权 client_id 映射为对外展示来源（例如 hermes:default -> hermes）。"""
    clean = str(client_id or "").strip()
    if clean == "hermes" or clean.startswith("hermes:"):
        return "hermes"
    return clean


@dataclass(frozen=True)
class AuthIdentity:
    """已鉴权调用方身份与服务端映射域。"""

    client_id: str
    domain: str
    can_casual: bool = False

    @property
    def display_source(self) -> str:
        """用于笔记 source、日记作者与接力 updated_by 的展示来源名。"""
        return display_client_id(self.client_id)


class AuthError(Exception):
    """鉴权失败异常，携带 HTTP 状态码与 JSON 错误码。"""

    def __init__(self, status_code: int, error: str, detail: str = "") -> None:
        super().__init__(detail or error)
        self.status_code = status_code
        self.error = error
        self.detail = detail


def hash_token(token: str) -> str:
    """计算明文 token 的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _load_tokens_map(path: Path) -> dict[str, str]:
    """加载并校验 tokens.json（带基于 (mtime_ns, size) 的内存缓存）；缺失或损坏时抛出 503 AuthError。"""
    cache_key = path.resolve()
    try:
        st = path.stat()
    except OSError as exc:
        with _TOKENS_CACHE_LOCK:
            _TOKENS_CACHE.pop(cache_key, None)
        raise AuthError(503, "auth_unavailable", f"tokens file missing: {path}") from exc

    sig_mtime = st.st_mtime_ns
    sig_size = st.st_size
    with _TOKENS_CACHE_LOCK:
        cached = _TOKENS_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig_mtime and cached[1] == sig_size:
            return cached[2]

    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        with _TOKENS_CACHE_LOCK:
            _TOKENS_CACHE.pop(cache_key, None)
        raise AuthError(503, "auth_unavailable", f"tokens file unreadable or invalid: {exc}") from exc

    if not isinstance(raw, dict):
        with _TOKENS_CACHE_LOCK:
            _TOKENS_CACHE.pop(cache_key, None)
        raise AuthError(503, "auth_unavailable", "tokens file must be a JSON object")

    tokens_map: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            with _TOKENS_CACHE_LOCK:
                _TOKENS_CACHE.pop(cache_key, None)
            raise AuthError(503, "auth_unavailable", "tokens entries must map string hash to string client_id")
        tokens_map[k.lower()] = v

    with _TOKENS_CACHE_LOCK:
        if len(_TOKENS_CACHE) >= _TOKENS_CACHE_MAX_ENTRIES and cache_key not in _TOKENS_CACHE:
            oldest_key = next(iter(_TOKENS_CACHE))
            _TOKENS_CACHE.pop(oldest_key, None)
        _TOKENS_CACHE[cache_key] = (sig_mtime, sig_size, tokens_map)
    return tokens_map


def authenticate_bearer(
    auth_header: str | None,
    config: AppConfig,
    tokens_path: Path | None = None,
) -> AuthIdentity:
    """校验 Authorization: Bearer <token> 并映射到 memory.yaml 中的 client/domain。"""
    resolved_tokens_path = tokens_path if tokens_path is not None else default_tokens_path()
    tokens_map = _load_tokens_map(resolved_tokens_path)

    if not auth_header or not isinstance(auth_header, str):
        raise AuthError(403, "unauthenticated", "missing Authorization header")

    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthError(403, "unauthenticated", "invalid Authorization header format")

    token_digest = hash_token(parts[1].strip()).lower()
    matched_client: str | None = None
    for stored_digest, client_id in tokens_map.items():
        if hmac.compare_digest(token_digest, stored_digest):
            matched_client = client_id
            break

    if not matched_client:
        raise AuthError(403, "unauthenticated", "unknown token")

    client_cfg = config.memory.clients.get(matched_client)
    if not isinstance(client_cfg, dict) or not client_cfg.get("domain"):
        raise AuthError(403, "unauthenticated", f"client not configured in memory.yaml: {matched_client}")

    return AuthIdentity(
        client_id=matched_client,
        domain=str(client_cfg["domain"]),
        can_casual=bool(client_cfg.get("can_casual", False)),
    )
