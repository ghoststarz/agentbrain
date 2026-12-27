"""配置加载与路径解析模块，读取 broker.yaml、memory.yaml 与 persona.yaml。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml


def default_runtime_root() -> Path:
    """返回本机运行时目录（索引、版本戳、审计、锁、日志）。

    优先级：`AGENTBRAIN_HOME` → `%LOCALAPPDATA%/agentbrain`（Windows）
    → `$XDG_DATA_HOME/agentbrain` 或 `~/.local/share/agentbrain`（POSIX）。
    这样仓库里不需要写任何机器相关的绝对路径。
    """
    env_override = os.environ.get("AGENTBRAIN_HOME")
    if env_override:
        return Path(env_override).expanduser()
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "agentbrain"
    xdg_data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data_home).expanduser() if xdg_data_home else Path.home() / ".local" / "share"
    return base / "agentbrain"


def default_broker_config_path() -> Path:
    """获取默认的本机 broker.yaml 路径。"""
    env_override = os.environ.get("AGENTBRAIN_BROKER_CONFIG")
    if env_override:
        return Path(env_override).expanduser()
    return default_runtime_root() / "broker.yaml"


_DEFAULT_ENTITY_WHITELIST: tuple[str, ...] = (
    "STATE.md",
    "BOX.md",
    "_Overview.md",
    "COGNITION.md",
)

_DEFAULT_INTEREST_SEEDS: tuple[str, ...] = (
    "独立游戏机制与交互设计",
    "科学新发现与奇妙冷知识",
    "建筑光影与城市空间美学",
    "天文深海与自然奇观",
)

_DEFAULT_CASUAL_CHANNEL_STYLE = "自然松弛的熟人短消息口语，不端架子，不写播报腔"


def derive_agent_name(profile: str) -> str:
    """从 profile 名动态推导默认 agent_name（不硬编码任何特定人格名）。"""
    clean = str(profile or "").strip()
    if clean and clean.lower() not in ("default", "work"):
        return clean.capitalize()
    return "Assistant"


def _coerce_str_tuple(val: Any) -> tuple[str, ...]:
    if val is None:
        return ()
    if isinstance(val, str):
        s = val.strip()
        return (s,) if s else ()
    if isinstance(val, (list, tuple, set, frozenset)):
        out: list[str] = []
        for item in val:
            s = str(item or "").strip()
            if s and s not in out:
                out.append(s)
        return tuple(out)
    return ()


@dataclass(frozen=True)
class PersonaConfig:
    """人格称谓、实体白名单、渠道语气与好奇心种子配置。"""

    enabled: bool = True
    agent_name: str = ""
    self_pronoun: str = "我"
    user_chat_pronoun: str = "你"
    user_diary_label: str = "他"
    forbidden_self_pronouns: tuple[str, ...] = ("她",)
    entity_whitelist: tuple[str, ...] = _DEFAULT_ENTITY_WHITELIST
    cognition_file: str = "COGNITION.md"
    casual_channel_style: str = _DEFAULT_CASUAL_CHANNEL_STYLE
    interest_seeds: tuple[str, ...] = _DEFAULT_INTEREST_SEEDS
    diary_style_examples: tuple[str, ...] = ()
    _agent_name_explicit: bool = field(default=False, init=False, repr=False, compare=False)
    _base_entity_whitelist: tuple[str, ...] = field(default=(), init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        raw_name = str(self.agent_name or "").strip()
        if raw_name:
            object.__setattr__(self, "_agent_name_explicit", True)
            eff_name = raw_name
        else:
            object.__setattr__(self, "_agent_name_explicit", False)
            eff_name = "Assistant"
        object.__setattr__(self, "agent_name", eff_name)

        self_p = str(self.self_pronoun or "我").strip() or "我"
        chat_p = str(self.user_chat_pronoun or "你").strip() or "你"
        diary_l = str(self.user_diary_label or "用户").strip() or "用户"
        cog_file = str(self.cognition_file or "COGNITION.md").strip() or "COGNITION.md"
        style = (
            str(self.casual_channel_style or _DEFAULT_CASUAL_CHANNEL_STYLE).strip()
            or _DEFAULT_CASUAL_CHANNEL_STYLE
        )
        object.__setattr__(self, "self_pronoun", self_p)
        object.__setattr__(self, "user_chat_pronoun", chat_p)
        object.__setattr__(self, "user_diary_label", diary_l)
        object.__setattr__(self, "cognition_file", cog_file)
        object.__setattr__(self, "casual_channel_style", style)

        object.__setattr__(
            self,
            "forbidden_self_pronouns",
            _coerce_str_tuple(self.forbidden_self_pronouns),
        )
        object.__setattr__(
            self,
            "interest_seeds",
            _coerce_str_tuple(self.interest_seeds),
        )
        object.__setattr__(
            self,
            "diary_style_examples",
            _coerce_str_tuple(self.diary_style_examples),
        )

        base_wl = _coerce_str_tuple(self.entity_whitelist) or _DEFAULT_ENTITY_WHITELIST
        object.__setattr__(self, "_base_entity_whitelist", base_wl)

        wl_list = list(base_wl)
        if cog_file and cog_file not in wl_list:
            wl_list.append(cog_file)
        if eff_name and eff_name != "Assistant":
            agent_doc = f"{eff_name}.md"
            if agent_doc not in wl_list:
                wl_list.append(agent_doc)
        object.__setattr__(self, "entity_whitelist", tuple(wl_list))

    @property
    def role_self_tag(self) -> str:
        """复盘证据中的自身角色标签，如 `[我/Assistant]`。"""
        name = self.agent_name or "Assistant"
        return f"[{self.self_pronoun}/{name}]"

    @property
    def role_user_tag(self) -> str:
        """复盘证据中的用户角色标签，如 `[他/用户]` 或 `[用户/用户]`。"""
        return f"[{self.user_diary_label}/用户]"

    def compile_forbidden_self_re(self) -> re.Pattern[str] | None:
        """按配置动态编译禁止自称的第三人称代词正则；未启用或列表为空时返回 None。"""
        if not self.enabled or not self.forbidden_self_pronouns:
            return None
        parts: list[str] = []
        for item in self.forbidden_self_pronouns:
            tok = str(item or "").strip()
            if not tok:
                continue
            if tok.isascii() and tok.isalpha():
                parts.append(rf"(?i:\b{re.escape(tok)}\b)")
            else:
                parts.append(re.escape(tok))
        if not parts:
            return None
        return re.compile("|".join(parts))


@dataclass(frozen=True)
class BrokerConfig:
    """本机运行的 broker.yaml 配置。"""

    vault_root: Path
    soul_path: Path | None
    port: int
    role: str
    index_dir: Path
    rev_dir: Path
    state_dir: Path
    audit_dir: Path
    log_dir: Path
    # agy（Antigravity CLI）全局规则文件路径。为 None 时用 ~/.gemini/GEMINI.md。
    # 必须在配置里可覆盖：否则任何用临时 config 跑起来的实例
    # （测试、第二份 vault、只读副本）都会写到真实的用户目录里，
    # 把真人格的 GEMINI.md 覆盖成测试夹具。
    agy_rules_path: Path | None = None
    # 可选的机器本地覆盖配置路径；为 None 时默认取 broker.yaml 同目录下的 memory.local.yaml。
    memory_local_path: Path | None = None
    # 可选的默认 profile 名；多 profile vault 未显式传参时优先使用此配置。
    default_profile: str = ""

    @property
    def db_path(self) -> Path:
        """返回 SQLite 索引库文件路径（位于运行时目录，不进入 vault）。"""
        return self.index_dir / "agentbrain.db"

    def proactive_db_path(self, profile: str = "default") -> Path:
        """返回指定 profile 的主动评审调度 SQLite 数据库路径（位于 state_dir，不进入 vault）。"""
        safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in profile.strip()) or "default"
        return self.state_dir / "proactive" / f"{safe}.db"

    def ensure_runtime_dirs(self) -> None:
        """确保所有运行时目录存在。"""
        for d in (
            self.index_dir,
            self.rev_dir,
            self.state_dir,
            self.audit_dir,
            self.log_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class RetrievalConfig:
    """检索与打分参数。"""

    seed_k: int = 5
    hops: int = 1
    max_chars: int = 1800
    hard_max_chars: int = 2400
    half_life_days: float = 30.0
    superseded_penalty: float = 0.3
    min_evidence: float = 0.30
    diary_inject_chars: int = 600
    diary_half_life_days: float = 60.0
    diary_min_score: float = 0.48
    focus_work_keywords: tuple[str, ...] = ()
    focus_personal_cues: tuple[str, ...] = ()


@dataclass(frozen=True)
class MediaConfig:
    """精选多模态记忆（40_Media）压缩与配额配置。"""

    enabled: bool = True
    root_dir: str = "40_Media"
    max_image_edge: int = 1600
    max_image_bytes: int = 300 * 1024
    max_video_seconds: float = 15.0
    max_video_bytes: int = 3 * 1024 * 1024
    max_audio_seconds: float = 60.0
    max_audio_bytes: int = 500 * 1024
    monthly_max_items: int = 15
    monthly_max_bytes: int = 20 * 1024 * 1024
    inject_max_chars: int = 400
    inject_min_score: float = 0.45
    half_life_days: float = 120.0
    ffmpeg_bin: str = ""


@dataclass(frozen=True)
class ImpulseConfig:
    """自主聊天念头池与后台发酵配置。"""

    ferment_enabled: bool = True
    ferment_max_per_cycle: int = 4
    ferment_daily_cap: int = 20
    ferment_timeout_s: float = 20.0
    explore_enabled: bool = True
    explore_daily_cap: int = 6
    explore_max_reads_per_run: int = 2
    explore_exa_daily_cap: int = 2
    explore_timeout_s: float = 25.0


class ProactiveConfigError(ValueError):
    """主动整理配置格式或安全校验失败（fail-closed）。"""


def _require_bool(raw: dict[str, Any], key: str, default: bool) -> bool:
    if key not in raw or raw[key] is None:
        return default
    val = raw[key]
    if not isinstance(val, bool):
        raise ProactiveConfigError(f"proactive.{key} 必须为布尔值，收到: {val!r}")
    return val


@dataclass(frozen=True)
class ProactiveConfig:
    """主动整理与后台评审调度配置（默认关闭）。"""

    enabled: bool = False
    event_capture: bool = False
    incremental_batch_size: int = 5
    incremental_prior_overlap_turns: int = 2
    nightly_hour: int = 23
    nightly_minute: int = 0
    lease_seconds: int = 300
    max_attempts: int = 5
    base_backoff_seconds: int = 30
    max_backoff_seconds: int = 3600
    max_payload_chars: int = 16000
    max_payload_chunks: int = 16
    retention_days: int = 30
    agy_ide_enabled: bool = False
    agy_ide_roots: tuple[Path, ...] = ()
    agy_ide_poll_seconds: int = 30
    worker_poll_seconds: int = 15
    model_endpoint: str = ""
    model_name: str = ""
    model_api_key_env: str = ""
    model_backend: str = ""
    hermes_profile: str = ""
    hermes_home: str = ""
    hermes_agent_dir: str = ""
    hermes_python: str = ""
    hermes_statedb_enabled: bool = True
    hermes_state_db_path: str = ""
    model_timeout_seconds: float = 30.0
    model_max_context_chars: int = 24000
    model_max_output_tokens: int = 8192
    archive_enabled: bool = False
    archive_after_days: int = 14
    section_archive_enabled: bool = False
    section_archive_after_days: int = 14
    section_archive_dry_run: bool = True
    section_archive_scope_prefix: str = "20_LongTerm/Facts/"
    nightly_always_diary: bool = False
    prefetch_min_score: float = 1.0
    section_audit_enabled: bool = False
    section_audit_min_similarity: float = 0.45
    section_audit_max_files: int = 3
    nightly_recent_diary_days: int = 3
    nightly_recent_diary_max_chars: int = 4000
    nightly_today_diary_max_chars: int = 3000
    nightly_split_enabled: bool = True
    nightly_split_threshold_chars: int = 0
    nightly_enabled: bool = True
    diary_dedupe_similarity: float = 0.60
    diary_max_entries_per_day: int = 0


_KNOWN_PROACTIVE_KEYS = frozenset(f.name for f in fields(ProactiveConfig))


_VALID_MODEL_BACKENDS = frozenset({"", "auto", "hermes", "openai_compatible"})


def resolve_effective_model_backend(cfg: ProactiveConfig) -> str:
    """解析生效的后台评审模型通道：默认使用 Hermes 框架路由，显式配置或遗留端点则走 OpenAI 兼容。"""
    raw = cfg.model_backend.strip().lower()
    if raw not in _VALID_MODEL_BACKENDS:
        raise ProactiveConfigError(
            f"proactive.model_backend 无效: {cfg.model_backend!r}（仅支持 hermes / openai_compatible）"
        )
    if raw in ("hermes", "openai_compatible"):
        return raw
    if cfg.model_endpoint.strip() or cfg.model_name.strip():
        return "openai_compatible"
    return "hermes"


def _validate_hermes_profile_name(profile: str) -> None:
    p = profile.strip()
    if not p:
        return
    if "/" in p or "\\" in p or ".." in p or "\x00" in p:
        raise ProactiveConfigError(f"proactive.hermes_profile 包含非法路径字符: {profile!r}")


def validate_proactive_worker_config(cfg: ProactiveConfig) -> None:
    """校验主动评审 worker 发起模型请求前的配置完整性（fail-closed）。"""
    if not cfg.enabled:
        raise ProactiveConfigError("proactive.enabled 为 false，禁止后台模型调用")
    if cfg.model_timeout_seconds <= 0:
        raise ProactiveConfigError("proactive.model_timeout_seconds 必须 > 0")
    if cfg.model_max_context_chars < 512:
        raise ProactiveConfigError("proactive.model_max_context_chars 必须 >= 512")
    if cfg.model_max_output_tokens < 64:
        raise ProactiveConfigError("proactive.model_max_output_tokens 必须 >= 64")

    backend = resolve_effective_model_backend(cfg)
    if backend == "openai_compatible":
        ep = cfg.model_endpoint.strip()
        if not (ep.startswith("http://") or ep.startswith("https://")):
            raise ProactiveConfigError(f"proactive.model_endpoint 必须为 http(s) URL: {ep!r}")
        if not cfg.model_name.strip():
            raise ProactiveConfigError("proactive.model_name 不能为空")
        env_name = cfg.model_api_key_env.strip()
        if env_name:
            if (
                env_name.startswith(("sk-", "ghp_", "AIza", "xox"))
                or "=" in env_name
                or any(ch.isspace() for ch in env_name)
                or not env_name.replace("_", "").isalnum()
            ):
                raise ProactiveConfigError(
                    "proactive.model_api_key_env 必须是环境变量名，不能直接填写密钥"
                )
        return

    _validate_hermes_profile_name(cfg.hermes_profile)
    for field_name, val in (
        ("hermes_home", cfg.hermes_home),
        ("hermes_agent_dir", cfg.hermes_agent_dir),
        ("hermes_python", cfg.hermes_python),
    ):
        if "\x00" in val:
            raise ProactiveConfigError(f"proactive.{field_name} 包含非法空字节")


@dataclass(frozen=True)
class MemoryConfig:
    """记忆域 memory.yaml 配置。"""

    schema: int = 1
    profile: str = "default"
    identity_mode: str = "pointer"
    clients: dict[str, dict[str, Any]] = field(default_factory=dict)
    inject: dict[str, dict[str, Any]] = field(default_factory=dict)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    hot_max_chars: int = 1500
    diary_gate: bool = False
    # 日记目录布局：flat（30_Diary/Public/2026-11-29.md）或 year_month（30_Diary/Public/2026/11/2026-11-29.md）
    diary_layout: str = "flat"
    proactive: ProactiveConfig = field(default_factory=ProactiveConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    impulse: ImpulseConfig = field(default_factory=ImpulseConfig)
    persona: PersonaConfig = field(default_factory=PersonaConfig)

    def __post_init__(self) -> None:
        if not self.persona._agent_name_explicit:
            derived = derive_agent_name(self.profile)
            updated = PersonaConfig(
                enabled=self.persona.enabled,
                agent_name=derived,
                self_pronoun=self.persona.self_pronoun,
                user_chat_pronoun=self.persona.user_chat_pronoun,
                user_diary_label=self.persona.user_diary_label,
                forbidden_self_pronouns=self.persona.forbidden_self_pronouns,
                entity_whitelist=self.persona._base_entity_whitelist or _DEFAULT_ENTITY_WHITELIST,
                cognition_file=self.persona.cognition_file,
                casual_channel_style=self.persona.casual_channel_style,
                interest_seeds=self.persona.interest_seeds,
                diary_style_examples=self.persona.diary_style_examples,
            )
            object.__setattr__(updated, "_agent_name_explicit", False)
            object.__setattr__(self, "persona", updated)


@dataclass(frozen=True)
class AppConfig:
    """聚合后的完整配置对象。"""

    broker: BrokerConfig
    memory: MemoryConfig
    broker_config_path: Path
    memory_config_path: Path

    @property
    def profile_dir(self) -> Path:
        """返回当前记忆域在 vault 中的根目录。"""
        return self.broker.vault_root / "profiles" / self.memory.profile

    @property
    def proactive_db_path(self) -> Path:
        """返回当前 profile 的主动评审调度 SQLite 数据库路径（位于 state_dir）。"""
        return self.broker.proactive_db_path(self.memory.profile)


_BRACE_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand_portable_path(raw: str | Path) -> str:
    """展开 ~、%VAR%、$VAR 与 ${VAR} 环境变量，返回规范化字符串。"""
    text = str(raw).strip()
    if not text:
        return ""
    text = _BRACE_ENV_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)), text)
    return os.path.expandvars(os.path.expanduser(text))


def _resolve_path(raw: str | Path) -> Path:
    """解析路径并展开环境变量，保留空格与中文字符。"""
    return Path(expand_portable_path(raw)).resolve()


def load_broker_config(path: str | Path | None = None) -> tuple[BrokerConfig, Path]:
    """加载本机 broker.yaml。"""
    cfg_path = Path(path) if path is not None else default_broker_config_path()
    if not cfg_path.exists():
        raise FileNotFoundError(f"找不到 broker.yaml: {cfg_path}")

    raw: dict[str, Any] = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    agy_raw = raw.get("agy_rules_path")
    local_raw = raw.get("memory_local_path")
    runtime_root = default_runtime_root()
    soul_raw = raw.get("soul_path")
    default_prof = str(raw.get("default_profile") or "").strip()

    def _runtime_dir(key: str, default_sub: str) -> Path:
        """运行时目录可省略：默认落在 default_runtime_root() 下，避免仓库里写机器绝对路径。"""
        val = raw.get(key)
        return _resolve_path(val) if val else (runtime_root / default_sub).resolve()

    broker = BrokerConfig(
        vault_root=_resolve_path(raw["vault_root"]),
        soul_path=_resolve_path(soul_raw) if soul_raw else None,
        port=int(raw.get("port", 18765)),
        role=str(raw.get("role", "primary")),
        index_dir=_runtime_dir("index_dir", "index"),
        rev_dir=_runtime_dir("rev_dir", "rev"),
        state_dir=_runtime_dir("state_dir", "state"),
        audit_dir=_runtime_dir("audit_dir", "audit"),
        log_dir=_runtime_dir("log_dir", "logs"),
        agy_rules_path=_resolve_path(agy_raw) if agy_raw else None,
        memory_local_path=_resolve_path(local_raw) if local_raw else None,
        default_profile=default_prof,
    )
    return broker, cfg_path


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """深度合并两个映射：dict 逐层合并，list 与标量整体替换。"""
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def resolve_default_profile(vault_root: Path, default_hint: str | None = None) -> str:
    """动态解析默认 profile：default_hint (broker.yaml default_profile) → AGENTBRAIN_PROFILE
    → vault/profiles 下唯一目录 → 多目录时优先 default，否则报错提示显式指定。
    """
    hint = str(default_hint or "").strip()
    if hint:
        return hint

    env_profile = os.environ.get("AGENTBRAIN_PROFILE", "").strip()
    if env_profile:
        return env_profile

    if default_hint is None:
        env_broker = os.environ.get("AGENTBRAIN_BROKER_CONFIG", "").strip()
        if env_broker:
            b_path = Path(env_broker).expanduser()
            if b_path.is_file():
                try:
                    b_raw = yaml.safe_load(b_path.read_text(encoding="utf-8")) or {}
                    if isinstance(b_raw, dict) and b_raw.get("default_profile"):
                        b_vault = b_raw.get("vault_root")
                        if not b_vault or _resolve_path(b_vault) == Path(vault_root).resolve():
                            b_prof = str(b_raw["default_profile"]).strip()
                            if b_prof:
                                return b_prof
                except Exception:  # noqa: BLE001
                    pass

    profiles_dir = Path(vault_root) / "profiles"
    with_mem: list[str] = []
    all_subdirs: list[str] = []
    try:
        for d in profiles_dir.iterdir():
            if not d.is_dir() or d.name.startswith("."):
                continue
            all_subdirs.append(d.name)
            if (d / "memory.yaml").is_file():
                with_mem.append(d.name)
    except OSError:
        pass

    names = sorted(with_mem) if with_mem else sorted(all_subdirs)
    if len(names) == 1:
        return names[0]
    if len(names) > 1:
        if "default" in names:
            return "default"
        raise ProactiveConfigError(
            f"vault 下存在多个 profile ({', '.join(names)})，"
            "请在 broker.yaml 配置 default_profile 或显式指定 --profile"
        )
    return "default"


def detect_profile(
    vault_root: Path,
    explicit: str = "",
    *,
    default_hint: str | None = None,
) -> str:
    """解析记忆域 profile：显式参数 → resolve_default_profile。"""
    clean = (explicit or "").strip()
    if clean:
        return clean
    return resolve_default_profile(vault_root, default_hint=default_hint)


def _parse_persona_config(persona_raw: dict[str, Any], resolved_profile: str) -> PersonaConfig:
    """将合并后的 persona 字典解析为 PersonaConfig。"""
    if "enabled" in persona_raw and persona_raw["enabled"] is not None:
        if not isinstance(persona_raw["enabled"], bool):
            raise ProactiveConfigError(
                f"persona.enabled 必须为布尔值，收到: {persona_raw['enabled']!r}"
            )
        enabled = persona_raw["enabled"]
    else:
        enabled = True

    raw_agent_name = str(persona_raw.get("agent_name") or "").strip()
    explicit_name = bool(raw_agent_name)
    agent_name = raw_agent_name if explicit_name else derive_agent_name(resolved_profile)

    self_pronoun = str(persona_raw.get("self_pronoun") or "我").strip() or "我"
    user_chat_pronoun = str(persona_raw.get("user_chat_pronoun") or "你").strip() or "你"

    if "user_diary_label" in persona_raw and persona_raw["user_diary_label"] is not None:
        user_diary_label = str(persona_raw["user_diary_label"]).strip() or ("他" if enabled else "用户")
    else:
        user_diary_label = "他" if enabled else "用户"

    def _list_field(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        if key not in persona_raw or persona_raw[key] is None:
            return default
        val = persona_raw[key]
        if not isinstance(val, (list, tuple)):
            raise ProactiveConfigError(f"persona.{key} 必须为列表，收到: {val!r}")
        return tuple(str(x).strip() for x in val if str(x).strip())

    forbidden_self_pronouns = _list_field("forbidden_self_pronouns", ("她",))
    entity_whitelist = _list_field("entity_whitelist", _DEFAULT_ENTITY_WHITELIST)
    interest_seeds = _list_field("interest_seeds", _DEFAULT_INTEREST_SEEDS)
    diary_style_examples = _list_field("diary_style_examples", ())

    cognition_file = str(persona_raw.get("cognition_file") or "COGNITION.md").strip() or "COGNITION.md"
    casual_channel_style = (
        str(persona_raw.get("casual_channel_style") or _DEFAULT_CASUAL_CHANNEL_STYLE).strip()
        or _DEFAULT_CASUAL_CHANNEL_STYLE
    )

    cfg = PersonaConfig(
        enabled=enabled,
        agent_name=agent_name,
        self_pronoun=self_pronoun,
        user_chat_pronoun=user_chat_pronoun,
        user_diary_label=user_diary_label,
        forbidden_self_pronouns=forbidden_self_pronouns,
        entity_whitelist=entity_whitelist,
        cognition_file=cognition_file,
        casual_channel_style=casual_channel_style,
        interest_seeds=interest_seeds,
        diary_style_examples=diary_style_examples,
    )
    object.__setattr__(cfg, "_agent_name_explicit", explicit_name)
    return cfg


def load_memory_config(
    vault_root: Path,
    profile: str = "",
    *,
    local_override_path: Path | None = None,
) -> tuple[MemoryConfig, Path]:
    """加载 vault 内指定 profile 的 memory.yaml / persona.yaml，并可选深度合并本机覆盖层。"""
    resolved_profile = (profile or "").strip() or resolve_default_profile(vault_root)
    profile_dir = vault_root / "profiles" / resolved_profile
    mem_path = profile_dir / "memory.yaml"
    if not mem_path.exists():
        raise FileNotFoundError(f"找不到 memory.yaml: {mem_path}")

    raw_loaded = yaml.safe_load(mem_path.read_text(encoding="utf-8"))
    if raw_loaded is None:
        raw: dict[str, Any] = {}
    elif isinstance(raw_loaded, dict):
        raw = raw_loaded
    else:
        raise ProactiveConfigError("memory.yaml 顶层必须为映射对象")

    local_persona_override: dict[str, Any] = {}
    if local_override_path is not None and local_override_path.exists():
        override_loaded = yaml.safe_load(local_override_path.read_text(encoding="utf-8"))
        if override_loaded is not None:
            if not isinstance(override_loaded, dict):
                raise ProactiveConfigError(
                    f"memory.local.yaml 顶层必须为映射对象: {local_override_path}"
                )
            if "persona" in override_loaded and override_loaded["persona"] is not None:
                if not isinstance(override_loaded["persona"], dict):
                    raise ProactiveConfigError("memory.local.yaml 中的 persona 必须为映射对象")
                local_persona_override = dict(override_loaded["persona"])
            raw = _deep_merge_dicts(raw, override_loaded)

    # 加载 PersonaConfig：先检查 <profile_dir>/persona.yaml，再与 memory.yaml 的 persona 段合并
    persona_file = profile_dir / "persona.yaml"
    file_persona_raw: dict[str, Any] = {}
    if persona_file.is_file():
        loaded_persona = yaml.safe_load(persona_file.read_text(encoding="utf-8"))
        if loaded_persona is not None:
            if not isinstance(loaded_persona, dict):
                raise ProactiveConfigError(f"persona.yaml 顶层必须为映射对象: {persona_file}")
            file_persona_raw = dict(loaded_persona)

    mem_persona_orig = (raw_loaded or {}).get("persona") if isinstance(raw_loaded, dict) else None
    if mem_persona_orig is not None and not isinstance(mem_persona_orig, dict):
        raise ProactiveConfigError("memory.yaml 中的 persona 必须为映射对象")

    merged_persona_raw: dict[str, Any] = dict(file_persona_raw)
    if isinstance(mem_persona_orig, dict):
        merged_persona_raw = _deep_merge_dicts(dict(mem_persona_orig), merged_persona_raw)
    if local_persona_override:
        merged_persona_raw = _deep_merge_dicts(merged_persona_raw, local_persona_override)

    effective_profile_name = str(raw.get("profile") or resolved_profile).strip() or resolved_profile
    persona_cfg = _parse_persona_config(merged_persona_raw, effective_profile_name)

    ret_raw = raw.get("retrieval") or {}
    diary_raw = raw.get("diary") or {}

    def _as_str_tuple(val: Any) -> tuple[str, ...]:
        if isinstance(val, (list, tuple)):
            return tuple(str(x).strip() for x in val if str(x).strip())
        return ()

    retrieval = RetrievalConfig(
        seed_k=int(ret_raw.get("seed_k", 5)),
        hops=int(ret_raw.get("hops", 1)),
        max_chars=int(ret_raw.get("max_chars", 1800)),
        hard_max_chars=int(ret_raw.get("hard_max_chars", 2400)),
        half_life_days=float(ret_raw.get("half_life_days", 30)),
        superseded_penalty=float(ret_raw.get("superseded_penalty", 0.3)),
        min_evidence=float(ret_raw.get("min_evidence", 0.30)),
        diary_inject_chars=int(
            ret_raw.get("diary_inject_chars", diary_raw.get("inject_chars", 600))
        ),
        diary_half_life_days=float(
            ret_raw.get("diary_half_life_days", diary_raw.get("half_life_days", 60.0))
        ),
        diary_min_score=float(
            ret_raw.get("diary_min_score", diary_raw.get("min_score", 0.25))
        ),
        focus_work_keywords=_as_str_tuple(
            ret_raw.get("focus_work_keywords", diary_raw.get("focus_work_keywords"))
        ),
        focus_personal_cues=_as_str_tuple(
            ret_raw.get("focus_personal_cues", diary_raw.get("focus_personal_cues"))
        ),
    )
    identity_raw = raw.get("identity") or {}
    working_raw = raw.get("working") or {}
    diary_layout = str(diary_raw.get("layout") or "flat").strip().lower()
    if diary_layout not in ("flat", "year_month"):
        raise ProactiveConfigError(
            f"memory.yaml 的 diary.layout 只能是 flat / year_month，收到: {diary_layout!r}"
        )
    proactive_raw = raw.get("proactive")
    if proactive_raw is None:
        proactive_raw = {}
    elif not isinstance(proactive_raw, dict):
        raise ProactiveConfigError("memory.yaml 中的 proactive 必须为映射对象")

    unknown_proactive = sorted(set(proactive_raw.keys()) - _KNOWN_PROACTIVE_KEYS)
    if unknown_proactive:
        raise ProactiveConfigError(
            f"proactive 包含未知配置键: {', '.join(unknown_proactive)}"
        )

    enabled = _require_bool(proactive_raw, "enabled", False)
    event_capture = _require_bool(proactive_raw, "event_capture", False)
    agy_ide_enabled = _require_bool(proactive_raw, "agy_ide_enabled", False)
    nightly_enabled = _require_bool(proactive_raw, "nightly_enabled", True)

    nightly_hour = int(proactive_raw.get("nightly_hour", 23))
    nightly_minute = int(proactive_raw.get("nightly_minute", 0))
    if not (0 <= nightly_hour <= 23) or not (0 <= nightly_minute <= 59):
        raise ProactiveConfigError(
            f"proactive.nightly_hour/minute 超出范围: {nightly_hour}:{nightly_minute}"
        )

    raw_roots = proactive_raw.get("agy_ide_roots")
    if raw_roots is None:
        agy_ide_roots: tuple[Path, ...] = ()
    elif isinstance(raw_roots, list):
        agy_ide_roots = tuple(_resolve_path(p) for p in raw_roots if str(p).strip())
    else:
        raise ProactiveConfigError("proactive.agy_ide_roots 必须为路径列表")

    model_api_key_env = str(proactive_raw.get("model_api_key_env") or "").strip()
    if model_api_key_env and (
        model_api_key_env.startswith(("sk-", "ghp_", "AIza", "xox"))
        or "=" in model_api_key_env
        or any(ch.isspace() for ch in model_api_key_env)
    ):
        raise ProactiveConfigError(
            "proactive.model_api_key_env 必须是环境变量名，不能直接存放密钥"
        )

    model_timeout_seconds = float(proactive_raw.get("model_timeout_seconds", 30.0))
    model_max_context_chars = int(proactive_raw.get("model_max_context_chars", 24000))
    model_max_output_tokens = int(proactive_raw.get("model_max_output_tokens", 8192))
    if enabled and (
        model_timeout_seconds <= 0
        or model_max_context_chars < 512
        or model_max_output_tokens < 64
    ):
        raise ProactiveConfigError("proactive 已启用但模型超时或上下文预算参数非法")

    section_audit_enabled = _require_bool(proactive_raw, "section_audit_enabled", False)
    section_audit_min_similarity = float(proactive_raw.get("section_audit_min_similarity", 0.45))
    if not (0.0 <= section_audit_min_similarity <= 1.0):
        raise ProactiveConfigError(
            f"proactive.section_audit_min_similarity 必须在 [0.0, 1.0] 范围内，收到: {section_audit_min_similarity!r}"
        )
    section_audit_max_files = max(1, int(proactive_raw.get("section_audit_max_files", 3)))
    diary_dedupe_similarity = float(proactive_raw.get("diary_dedupe_similarity", 0.60))
    if not (0.0 <= diary_dedupe_similarity <= 1.0):
        raise ProactiveConfigError(
            f"proactive.diary_dedupe_similarity 必须在 [0.0, 1.0] 范围内，收到: {diary_dedupe_similarity!r}"
        )
    raw_diary_max = proactive_raw.get("diary_max_entries_per_day")
    diary_max_entries_per_day = max(0, int(0 if raw_diary_max is None else raw_diary_max))

    proactive = ProactiveConfig(
        enabled=enabled,
        event_capture=event_capture,
        incremental_batch_size=max(1, int(proactive_raw.get("incremental_batch_size", 5))),
        incremental_prior_overlap_turns=max(0, int(proactive_raw.get("incremental_prior_overlap_turns", 2))),
        nightly_hour=nightly_hour,
        nightly_minute=nightly_minute,
        lease_seconds=max(1, int(proactive_raw.get("lease_seconds", 300))),
        max_attempts=max(1, int(proactive_raw.get("max_attempts", 5))),
        base_backoff_seconds=max(1, int(proactive_raw.get("base_backoff_seconds", 30))),
        max_backoff_seconds=max(1, int(proactive_raw.get("max_backoff_seconds", 3600))),
        max_payload_chars=max(256, int(proactive_raw.get("max_payload_chars", 16000))),
        max_payload_chunks=max(1, int(proactive_raw.get("max_payload_chunks", 16))),
        retention_days=max(1, int(proactive_raw.get("retention_days", 30))),
        agy_ide_enabled=agy_ide_enabled,
        agy_ide_roots=agy_ide_roots,
        agy_ide_poll_seconds=max(5, int(proactive_raw.get("agy_ide_poll_seconds", 30))),
        worker_poll_seconds=max(1, int(proactive_raw.get("worker_poll_seconds", 15))),
        model_endpoint=str(proactive_raw.get("model_endpoint") or "").strip(),
        model_name=str(proactive_raw.get("model_name") or "").strip(),
        model_api_key_env=model_api_key_env,
        model_backend=str(proactive_raw.get("model_backend") or "").strip(),
        hermes_profile=str(proactive_raw.get("hermes_profile") or "").strip(),
        hermes_home=expand_portable_path(str(proactive_raw.get("hermes_home") or "")),
        hermes_agent_dir=expand_portable_path(str(proactive_raw.get("hermes_agent_dir") or "")),
        hermes_python=expand_portable_path(str(proactive_raw.get("hermes_python") or "")),
        hermes_statedb_enabled=_require_bool(proactive_raw, "hermes_statedb_enabled", True),
        hermes_state_db_path=expand_portable_path(str(proactive_raw.get("hermes_state_db_path") or "")),
        model_timeout_seconds=model_timeout_seconds,
        model_max_context_chars=model_max_context_chars,
        model_max_output_tokens=model_max_output_tokens,
        archive_enabled=_require_bool(proactive_raw, "archive_enabled", False),
        archive_after_days=max(1, int(proactive_raw.get("archive_after_days", 14))),
        section_archive_enabled=_require_bool(proactive_raw, "section_archive_enabled", False),
        section_archive_after_days=max(1, int(proactive_raw.get("section_archive_after_days", 14))),
        section_archive_dry_run=_require_bool(proactive_raw, "section_archive_dry_run", True),
        section_archive_scope_prefix=(
            str(proactive_raw.get("section_archive_scope_prefix") or "20_LongTerm/Facts/")
            .replace("\\", "/")
            .strip()
            or "20_LongTerm/Facts/"
        ),
        nightly_always_diary=_require_bool(proactive_raw, "nightly_always_diary", False),
        prefetch_min_score=float(proactive_raw.get("prefetch_min_score", 1.0)),
        section_audit_enabled=section_audit_enabled,
        section_audit_min_similarity=section_audit_min_similarity,
        section_audit_max_files=section_audit_max_files,
        nightly_recent_diary_days=max(0, int(proactive_raw.get("nightly_recent_diary_days", 3))),
        nightly_recent_diary_max_chars=max(0, int(proactive_raw.get("nightly_recent_diary_max_chars", 4000))),
        nightly_today_diary_max_chars=max(0, int(proactive_raw.get("nightly_today_diary_max_chars", 3000))),
        nightly_split_enabled=_require_bool(proactive_raw, "nightly_split_enabled", True),
        nightly_split_threshold_chars=max(0, int(proactive_raw.get("nightly_split_threshold_chars", 0))),
        nightly_enabled=nightly_enabled,
        diary_dedupe_similarity=diary_dedupe_similarity,
        diary_max_entries_per_day=diary_max_entries_per_day,
    )
    if enabled:
        validate_proactive_worker_config(proactive)

    media_raw = raw.get("media") or {}
    if not isinstance(media_raw, dict):
        raise ProactiveConfigError("memory.yaml 中的 media 必须为映射对象")
    media_root_dir = str(media_raw.get("root_dir") or "40_Media").replace("\\", "/").strip("/") or "40_Media"
    if ".." in media_root_dir.split("/"):
        raise ProactiveConfigError(f"media.root_dir 包含非法路径: {media_root_dir!r}")
    media_cfg = MediaConfig(
        enabled=bool(media_raw.get("enabled", True)),
        root_dir=media_root_dir,
        max_image_edge=max(256, int(media_raw.get("max_image_edge", 1600))),
        max_image_bytes=max(16 * 1024, int(media_raw.get("max_image_bytes", 300 * 1024))),
        max_video_seconds=max(1.0, float(media_raw.get("max_video_seconds", 15.0))),
        max_video_bytes=max(64 * 1024, int(media_raw.get("max_video_bytes", 3 * 1024 * 1024))),
        max_audio_seconds=max(1.0, float(media_raw.get("max_audio_seconds", 60.0))),
        max_audio_bytes=max(32 * 1024, int(media_raw.get("max_audio_bytes", 500 * 1024))),
        monthly_max_items=max(1, int(media_raw.get("monthly_max_items", 15))),
        monthly_max_bytes=max(512 * 1024, int(media_raw.get("monthly_max_bytes", 20 * 1024 * 1024))),
        inject_max_chars=max(0, int(media_raw.get("inject_max_chars", 400))),
        inject_min_score=float(media_raw.get("inject_min_score", 0.45)),
        half_life_days=max(1.0, float(media_raw.get("half_life_days", 120.0))),
        ffmpeg_bin=expand_portable_path(str(media_raw.get("ffmpeg_bin") or "")),
    )

    impulse_raw = raw.get("impulse") or {}
    if not isinstance(impulse_raw, dict):
        raise ProactiveConfigError("memory.yaml 中的 impulse 必须为映射对象")
    impulse_cfg = ImpulseConfig(
        ferment_enabled=bool(impulse_raw.get("ferment_enabled", True)),
        ferment_max_per_cycle=max(0, int(impulse_raw.get("ferment_max_per_cycle", 4))),
        ferment_daily_cap=max(0, int(impulse_raw.get("ferment_daily_cap", 20))),
        ferment_timeout_s=max(3.0, float(impulse_raw.get("ferment_timeout_s", 20.0))),
        explore_enabled=bool(impulse_raw.get("explore_enabled", True)),
        explore_daily_cap=max(0, int(impulse_raw.get("explore_daily_cap", 6))),
        explore_max_reads_per_run=max(1, int(impulse_raw.get("explore_max_reads_per_run", 2))),
        explore_exa_daily_cap=max(0, int(impulse_raw.get("explore_exa_daily_cap", 2))),
        explore_timeout_s=max(5.0, float(impulse_raw.get("explore_timeout_s", 25.0))),
    )

    memory = MemoryConfig(
        schema=int(raw.get("schema", 1)),
        profile=effective_profile_name,
        identity_mode=str(identity_raw.get("mode", "pointer")),
        clients=dict(raw.get("clients") or {}),
        inject=dict(raw.get("inject") or {}),
        retrieval=retrieval,
        hot_max_chars=int(working_raw.get("hot_max_chars", 1500)),
        diary_gate=bool(diary_raw.get("gate", False)),
        diary_layout=diary_layout,
        proactive=proactive,
        media=media_cfg,
        impulse=impulse_cfg,
        persona=persona_cfg,
    )
    return memory, mem_path


def load_config(
    broker_path: str | Path | None = None,
    profile: str = "",
) -> AppConfig:
    """加载完整应用配置；profile 省略时从 broker.yaml default_profile 或 vault 自动探测。"""
    broker, b_path = load_broker_config(broker_path)
    local_override = (
        broker.memory_local_path
        if broker.memory_local_path is not None
        else (b_path.parent / "memory.local.yaml")
    )
    resolved_prof = detect_profile(
        broker.vault_root,
        profile,
        default_hint=broker.default_profile or None,
    )
    memory, m_path = load_memory_config(
        broker.vault_root,
        profile=resolved_prof,
        local_override_path=local_override,
    )
    return AppConfig(
        broker=broker,
        memory=memory,
        broker_config_path=b_path,
        memory_config_path=m_path,
    )
