"""Phase 2 人格解耦与配置化单元测试：
1. 静态扫描公开引擎代码（agentbrain/、integrations/、examples/persona.yaml.example），确保零硬编码特定人格名；
2. PersonaConfig 字段推导、白名单自动扩展、禁词正则编译、persona.yaml 与 memory.yaml 合并加载、多 profile 解析；
3. prompt_lib 两级提示词加载（profile 本地覆盖 + 包内模板占位符渲染）及复盘提示词新规校验；
4. render.py、links.py、rhythm.py、agy_rules.py 解耦行为与旧库向后兼容。
"""

from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path

import pytest
import yaml

import agentbrain.agy_rules as agy_rules_mod
import agentbrain.prompt_lib as prompt_lib_mod
from agentbrain.config import (
    AppConfig,
    BrokerConfig,
    MemoryConfig,
    PersonaConfig,
    ProactiveConfigError,
    derive_agent_name,
    load_config,
    load_memory_config,
    resolve_default_profile,
)
from agentbrain.links import LONGTERM_WHITELIST, rename_note, validate_longterm_filename
from agentbrain.proactive import ProactiveStore
from agentbrain.proactive_apply import BatchValidationError
from agentbrain.proactive_clock import ManualClock
from agentbrain.prompt_lib import list_prompts, load_prompt
from agentbrain.render import PERSPECTIVE_ANCHOR, build_perspective_anchor, render_boot
from agentbrain.rhythm import compute_rhythm_profile

REPO_ROOT = Path(__file__).resolve().parents[1]
_HARDCODED_PERSONA_RE = re.compile(r"lily", re.IGNORECASE)
_UNREPLACED_PLACEHOLDER_RE = re.compile(r"\{\{[a-zA-Z0-9_]+\}\}")


def _make_app_cfg(
    tmp_path: Path,
    *,
    profile: str = "nova",
    persona: PersonaConfig | None = None,
) -> AppConfig:
    vault = tmp_path / "vault"
    pdir = vault / "profiles" / profile
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "30_Diary/Public",
        "30_Diary/Private",
    ):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    (pdir / "10_Working" / "HOT.md").write_text("# HOT\n近期热记忆摘要。\n", encoding="utf-8")
    soul = tmp_path / "SOUL.md"
    soul.write_text(f"# SOUL\n你是{derive_agent_name(profile)}，存在于Hermes Agent上。\n", encoding="utf-8")
    rt = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault,
        soul_path=soul,
        port=18765,
        role="primary",
        index_dir=rt / "index",
        rev_dir=rt / "rev",
        state_dir=rt / "state",
        audit_dir=rt / "audit",
        log_dir=rt / "logs",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()
    mem_kwargs: dict = {
        "profile": profile,
        "inject": {
            "hermes": {"static_chars": 450, "prefetch_chars": 1200},
            "antigravity": {"boot_chars": 4000, "delta_chars": 300, "soul_chars": 1500},
        },
    }
    if persona is not None:
        mem_kwargs["persona"] = persona
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(**mem_kwargs),
        broker_config_path=rt / "broker.yaml",
        memory_config_path=pdir / "memory.yaml",
    )


def test_owned_phase2_modules_and_assets_have_zero_hardcoded_lily() -> None:
    targets = [
        REPO_ROOT / "agentbrain" / "config.py",
        REPO_ROOT / "agentbrain" / "prompt_lib.py",
        REPO_ROOT / "agentbrain" / "render.py",
        REPO_ROOT / "agentbrain" / "links.py",
        REPO_ROOT / "agentbrain" / "rhythm.py",
        REPO_ROOT / "agentbrain" / "agy_rules.py",
        REPO_ROOT / "agentbrain" / "acl.py",
        REPO_ROOT / "agentbrain" / "conflicts.py",
        REPO_ROOT / "agentbrain" / "proactive_hermes.py",
        REPO_ROOT / "agentbrain" / "cli.py",
        REPO_ROOT / "agentbrain" / "serve.py",
        REPO_ROOT / "agentbrain" / "mcp_server.py",
        REPO_ROOT / "examples" / "persona.yaml.example",
        *sorted((REPO_ROOT / "agentbrain" / "prompt_assets").glob("*.md")),
    ]
    offenders: list[str] = []
    for path in targets:
        assert path.is_file(), f"缺少文件: {path}"
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _HARDCODED_PERSONA_RE.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()}")
    assert not offenders, "Phase 2 模块/模板仍存在特定人格硬编码:\n" + "\n".join(offenders)


def test_examples_and_prompts_have_zero_hardcoded_lily_or_placeholders() -> None:
    prompt_dir = REPO_ROOT / "agentbrain" / "prompt_assets"
    md_files = sorted(prompt_dir.glob("*.md"))
    assert len(md_files) >= 11
    offenders: list[str] = []
    for path in [*md_files, REPO_ROOT / "examples" / "persona.yaml.example"]:
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if _HARDCODED_PERSONA_RE.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{line_no}: {line.strip()[:120]}")
    assert not offenders, "公共提示词资产或 persona 示例仍含硬编码人格名:\n" + "\n".join(offenders)


def test_persona_config_derivation_tags_whitelist_and_regex() -> None:
    # 1. 空/默认/work profile 均回退为 Assistant，且不把 Assistant.md 塞进白名单
    for neutral_prof in ("", "default", "work"):
        assert derive_agent_name(neutral_prof) == "Assistant"
        mc = MemoryConfig(profile=neutral_prof or "default")
        assert mc.persona.agent_name == "Assistant"
        assert mc.persona.role_self_tag == "[我/Assistant]"
        assert mc.persona.role_user_tag == "[他/用户]"
        assert "COGNITION.md" in mc.persona.entity_whitelist
        assert "Assistant.md" not in mc.persona.entity_whitelist

    # 2. 自定义 profile 自动首字母大写并动态放行 <AgentName>.md
    mc_nova = MemoryConfig(profile="nova")
    assert mc_nova.persona.agent_name == "Nova"
    assert mc_nova.persona.role_self_tag == "[我/Nova]"
    assert "Nova.md" in mc_nova.persona.entity_whitelist
    assert "COGNITION.md" in mc_nova.persona.entity_whitelist

    # 3. 禁词正则动态编译与空列表/禁用开关
    pat_default = mc_nova.persona.compile_forbidden_self_re()
    assert pat_default is not None and pat_default.search("今晚她有点困")
    assert PersonaConfig(forbidden_self_pronouns=()).compile_forbidden_self_re() is None
    assert PersonaConfig(enabled=False, forbidden_self_pronouns=("她",)).compile_forbidden_self_re() is None

    pat_multi = PersonaConfig(forbidden_self_pronouns=("她", "she")).compile_forbidden_self_re()
    assert pat_multi is not None
    assert pat_multi.search("She wrote a note")
    assert pat_multi.search("shell script") is None


def test_resolve_default_profile_and_multi_profile_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENTBRAIN_PROFILE", raising=False)
    monkeypatch.delenv("AGENTBRAIN_BROKER_CONFIG", raising=False)

    vault = tmp_path / "vault"
    p_alpha = vault / "profiles" / "alpha"
    p_alpha.mkdir(parents=True)
    (p_alpha / "memory.yaml").write_text("schema: 1\nprofile: alpha\n", encoding="utf-8")

    # 单目录自动探测
    assert resolve_default_profile(vault) == "alpha"

    # 多目录无 default 且未指定 default_hint 时报错
    p_beta = vault / "profiles" / "beta"
    p_beta.mkdir(parents=True)
    (p_beta / "memory.yaml").write_text("schema: 1\nprofile: beta\n", encoding="utf-8")
    with pytest.raises(ProactiveConfigError, match="多个 profile"):
        resolve_default_profile(vault)

    # broker.yaml 的 default_profile 显式指定优先
    assert resolve_default_profile(vault, default_hint="beta") == "beta"
    broker_path = tmp_path / "broker.yaml"
    broker_path.write_text(
        f'vault_root: "{vault.as_posix()}"\ndefault_profile: "beta"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENTBRAIN_HOME", str(tmp_path / "rt"))
    app_cfg = load_config(broker_path)
    assert app_cfg.memory.profile == "beta"
    assert app_cfg.memory.persona.agent_name == "Beta"

    # 若多目录中存在 default，则优先选 default
    p_def = vault / "profiles" / "default"
    p_def.mkdir(parents=True)
    (p_def / "memory.yaml").write_text("schema: 1\nprofile: default\n", encoding="utf-8")
    assert resolve_default_profile(vault) == "default"


def test_persona_yaml_example_and_merge_precedence(tmp_path: Path) -> None:
    example_path = REPO_ROOT / "examples" / "persona.yaml.example"
    example_raw = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    assert isinstance(example_raw, dict)
    assert example_raw["agent_name"] == "Assistant"
    assert example_raw["user_diary_label"] == "用户"
    assert example_raw["forbidden_self_pronouns"] == []
    assert "COGNITION.md" in example_raw["entity_whitelist"]

    vault = tmp_path / "vault"
    pdir = vault / "profiles" / "demo"
    pdir.mkdir(parents=True)

    # 1. 直接将 persona.yaml.example 放入 demo profile 即可加载
    (pdir / "memory.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "profile": "demo",
                "persona": {
                    "agent_name": "FallbackFromMemory",
                    "casual_channel_style": "来自 memory.yaml 的补充口吻",
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (pdir / "persona.yaml").write_text(
        yaml.safe_dump(
            {
                "agent_name": "Astra",
                "user_diary_label": "她",
                "forbidden_self_pronouns": [],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    local_override = tmp_path / "memory.local.yaml"
    local_override.write_text(
        yaml.safe_dump({"persona": {"cognition_file": "LOCAL_COG.md"}}, allow_unicode=True),
        encoding="utf-8",
    )

    mem_cfg, _ = load_memory_config(vault, profile="demo", local_override_path=local_override)
    assert mem_cfg.persona.agent_name == "Astra"
    assert mem_cfg.persona.user_diary_label == "她"
    assert mem_cfg.persona.forbidden_self_pronouns == ()
    assert mem_cfg.persona.casual_channel_style == "来自 memory.yaml 的补充口吻"
    assert mem_cfg.persona.cognition_file == "LOCAL_COG.md"
    assert "Astra.md" in mem_cfg.persona.entity_whitelist
    assert "LOCAL_COG.md" in mem_cfg.persona.entity_whitelist


def test_prompt_templating_override_and_new_review_rules(tmp_path: Path) -> None:
    prompt_lib_mod._CACHE.clear()

    # 1. config=None 保持全量模板中性渲染且无残留占位符
    for name in list_prompts():
        rendered = load_prompt(name)
        assert not _UNREPLACED_PLACEHOLDER_RE.search(rendered), f"{name} 存在未替换占位符"
        assert not _HARDCODED_PERSONA_RE.search(rendered), f"{name} 默认渲染出现硬编码人格"

    # 2. 传入自定义 PersonaConfig 时精确替换全部占位符与日记范例块
    custom_persona = PersonaConfig(
        agent_name="Nova",
        self_pronoun="我",
        user_chat_pronoun="你",
        user_diary_label="她",
        forbidden_self_pronouns=("它",),
        casual_channel_style="轻快简洁的即时消息口语",
        diary_style_examples=("私账 wander：「今晚的云像刚拆封的锡纸。」",),
    )
    cfg = _make_app_cfg(tmp_path, profile="nova", persona=custom_persona)
    diary_prompt = load_prompt("review_nightly_diary", config=cfg)
    assert diary_prompt.splitlines()[0].startswith("你是 Nova 本人")
    assert "[我/Nova]" in diary_prompt
    assert "[她/用户]" in diary_prompt
    assert "轻快简洁的即时消息口语" in diary_prompt
    assert "今晚的云像刚拆封的锡纸" in diary_prompt

    sys_prompt = load_prompt("review_system", config=cfg)
    assert "`Nova.md`" in sys_prompt
    assert "`COGNITION.md`" in sys_prompt
    # 校验四项新增复盘规范均已落地
    for required_token in (
        "今天只列三点",
        "第三方人物",
        "occurred_hint",
        "fact_kind",
        "tension_capture",
        "lens_upsert",
        "lens_split",
        "axiom_crystallize",
    ):
        assert required_token in sys_prompt, f"review_system 缺少 {required_token}"

    work_prompt = load_prompt("review_system_work", config=cfg)
    for required_token in ("今天只列三点", "第三方人物", "fact_kind", "lens_upsert"):
        assert required_token in work_prompt, f"review_system_work 缺少 {required_token}"

    idle_prompt = load_prompt("review_nightly_idle", config=cfg)
    assert '{"outcome":"operations","operations":[]}' in idle_prompt
    assert "0–1 条" in idle_prompt

    # 3. <profile_dir>/prompts/<name>.md 本地覆盖与热更新生效
    override_dir = cfg.profile_dir / "prompts"
    override_dir.mkdir(parents=True, exist_ok=True)
    override_file = override_dir / "review_nightly_work.md"
    override_file.write_text("自定义覆盖模板：我是 {{agent_name}}，标签 {{role_self_tag}}。", encoding="utf-8")
    assert load_prompt("review_nightly_work", config=cfg) == "自定义覆盖模板：我是 Nova，标签 [我/Nova]。"

    time.sleep(0.02)
    override_file.write_text("热更新第二版：{{agent_name}} 已生效。", encoding="utf-8")
    assert load_prompt("review_nightly_work", config=cfg) == "热更新第二版：Nova 已生效。"


def test_render_links_rhythm_agy_decoupling_and_legacy_lily_compatibility(tmp_path: Path) -> None:
    assert not _HARDCODED_PERSONA_RE.search(PERSPECTIVE_ANCHOR)
    assert "Lily.md" not in LONGTERM_WHITELIST
    assert "COGNITION.md" in LONGTERM_WHITELIST

    # 1. render_boot：persona.enabled=False 不注入视角锚定；enabled=True 动态渲染
    disabled_cfg = _make_app_cfg(
        tmp_path / "disabled",
        profile="work",
        persona=PersonaConfig(enabled=False),
    )
    boot_disabled = render_boot(disabled_cfg, target="antigravity")
    assert "视角锚定" not in boot_disabled["text"]

    nova_cfg = _make_app_cfg(
        tmp_path / "nova_env",
        profile="nova",
        persona=PersonaConfig(agent_name="Nova", user_diary_label="用户", forbidden_self_pronouns=()),
    )
    boot_nova = render_boot(nova_cfg, target="antigravity")
    assert "由我（Nova）以第一人称记下" in boot_nova["text"]
    assert "文中的「用户」" in boot_nova["text"]

    # 2. 旧 lily 库向后兼容：视角锚定逐字一致、Lily.md 与 COGNITION.md 均通过命名护栏
    lily_cfg = _make_app_cfg(tmp_path / "legacy_env", profile="lily")
    legacy_anchor = (
        "> 视角锚定：下方记忆均由我（Lily）以第一人称记下，文中的「他 / 用户」即此刻正在和我对话的「你」。"
        "对话时一律自称「我」、称对方「你」，绝不把我自己称作「她」，也绝不把眼前的「你」称作「他」。"
    )
    assert build_perspective_anchor(lily_cfg.memory.persona) == legacy_anchor
    assert legacy_anchor in render_boot(lily_cfg, target="antigravity")["text"]

    validate_longterm_filename("20_LongTerm/Entities/COGNITION.md")
    validate_longterm_filename("20_LongTerm/Entities/Lily.md", config=lily_cfg)
    validate_longterm_filename("20_LongTerm/Entities/Nova.md", config=nova_cfg)
    validate_longterm_filename("20_LongTerm/Entities/CustomBot.md", extra_whitelist=["CustomBot.md"])
    with pytest.raises(BatchValidationError):
        validate_longterm_filename("20_LongTerm/Entities/UnlistedEntity.md", config=nova_cfg)

    # rename_note 传递 config，允许重命名到当前 profile 的实体白名单文件
    seed_note = nova_cfg.profile_dir / "10_Working" / "draft.md"
    seed_note.write_text("---\ntype: entity\ntitle: 草稿\n---\n# 草稿\n", encoding="utf-8")
    ent_note = nova_cfg.profile_dir / "20_LongTerm" / "Entities" / "STATE.md"
    ent_note.write_text("---\ntype: entity\ntitle: STATE\n---\n# STATE\n", encoding="utf-8")
    res_rename = rename_note(nova_cfg, "20_LongTerm/Entities/STATE.md", "Nova", dry_run=True)
    assert res_rename["new_path"] == "20_LongTerm/Entities/Nova.md"

    # 3. rhythm.py 动态识别任意 [我/<Name>]: 与 [<Label>/用户]:，避免把助手回复里的词误判成用户起床线索
    tz = dt.timezone(dt.timedelta(hours=8))
    now_local = dt.datetime(2026, 12, 13, 14, 0, tzinfo=tz)
    now_utc = now_local.astimezone(dt.timezone.utc)
    clock = ManualClock(now_utc)
    pstore = ProactiveStore.from_app_config(nova_cfg, clock=clock)
    pstore.ingest_event(
        client="hermes",
        session_id="s-rhythm",
        event_id="ev-r1",
        event_kind="human_turn",
        occurred_at=dt.datetime(2026, 12, 13, 10, 0, tzinfo=tz).astimezone(dt.timezone.utc),
        content="[她/用户]: 刚起床伸个懒腰\n[我/Nova]: 我昨晚通宵了刚吃完午饭",
    )
    prof = compute_rhythm_profile(nova_cfg, now_utc=now_utc)
    assert prof["ok"] is True
    assert any("起床" in s for s in prof["today_signals"])
    assert not any("午饭" in s for s in prof["today_signals"])

    # 4. agy_rules 支持 profile 本地 prompts/agy_tool_rules.md 覆盖
    (nova_cfg.profile_dir / "prompts").mkdir(parents=True, exist_ok=True)
    (nova_cfg.profile_dir / "prompts" / "agy_tool_rules.md").write_text(
        "## 自定义工具规则\n- 来自 {{agent_name}} 的规则覆盖。",
        encoding="utf-8",
    )
    agy_text = agy_rules_mod.build_agy_rules(nova_cfg)
    assert "来自 Nova 的规则覆盖" in agy_text
