"""20_LongTerm/ 命名契约测试：校验器、MCP 入口自动补前缀、rename 拦截。

分层原则：
- ``validate_longterm_filename`` 是硬校验器，供 rename 与复盘批次使用；
- 底层 ``write_note`` 是原语，不拦自由标题；
- 「只给标题」的 MCP 入口负责用 ``normalize_note_title`` 自动补前缀。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentbrain.acl import AuthIdentity, hash_token
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig
from agentbrain.links import (
    normalize_note_title,
    rename_note,
    validate_longterm_filename,
)
from agentbrain.proactive_apply import BatchValidationError
from agentbrain.server import BrokerService


def _make_env(tmp_path: Path) -> tuple[AppConfig, Path, str]:
    vault_root = tmp_path / "vault"
    profile_dir = vault_root / "profiles" / "lily"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
        "20_LongTerm/MOC",
        "30_Diary/Public",
        "90_Archive",
    ):
        (profile_dir / sub).mkdir(parents=True, exist_ok=True)
    (profile_dir / "memory.yaml").write_text("schema: 1\nprofile: lily\n", encoding="utf-8")

    soul = tmp_path / "SOUL.md"
    soul.write_text("# Lily\nTest soul.\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    broker = BrokerConfig(
        vault_root=vault_root,
        soul_path=soul,
        port=18765,
        role="primary",
        index_dir=runtime / "index",
        rev_dir=runtime / "rev",
        state_dir=runtime / "state",
        audit_dir=runtime / "audit",
        log_dir=runtime / "logs",
        agy_rules_path=tmp_path / "GEMINI.md",
    )
    broker.ensure_runtime_dirs()
    cfg = AppConfig(
        broker=broker,
        memory=MemoryConfig(
            profile="lily",
            clients={"hermes": {"domain": "work", "can_casual": True}},
        ),
        broker_config_path=tmp_path / "broker.yaml",
        memory_config_path=profile_dir / "memory.yaml",
    )
    raw_token = "naming-guard-test-token"
    tokens_path = runtime / "tokens.json"
    tokens_path.write_text(json.dumps({hash_token(raw_token): "hermes"}), encoding="utf-8")
    return cfg, tokens_path, raw_token


@pytest.mark.parametrize(
    "rel_path",
    [
        "20_LongTerm/Facts/FACT-01-工作.md",
        "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md",
        "20_LongTerm/Projects/PROJ-02-Galaxy Attacker.md",
        "20_LongTerm/MOC/MOC-记忆系统索引.md",
        "20_LongTerm/Entities/COGNITION.md",
        "20_LongTerm/Entities/STATE.md",
        "20_LongTerm/Entities/BOX.md",
        "20_LongTerm/Projects/_Overview.md",
        # 10_Working 与 30_Diary 不受限
        "10_Working/任意名字.md",
        "30_Diary/Public/2026-12-05.md",
        "90_Archive/任意归档名.md",
    ],
)
def test_valid_filenames_pass_guard(rel_path: str) -> None:
    validate_longterm_filename(rel_path)


def test_profile_persona_entity_whitelist_passes_guard() -> None:
    validate_longterm_filename("20_LongTerm/Entities/Lily.md", config=MemoryConfig(profile="lily"))


@pytest.mark.parametrize(
    "rel_path",
    [
        "20_LongTerm/Facts/地图之外文章v3按六段新架构落盘.md",
        "20_LongTerm/Facts/FACT-1-一位数字不行.md",
        "20_LongTerm/Decisions/adr-01-小写前缀.md",
        "20_LongTerm/Entities/RandomEntity.md",
        "20_LongTerm/Facts/FACT-01-.md",
    ],
)
def test_invalid_longterm_filenames_rejected(rel_path: str) -> None:
    with pytest.raises(BatchValidationError) as exc_info:
        validate_longterm_filename(rel_path)
    msg = str(exc_info.value)
    assert Path(rel_path).name in msg
    assert "FACT|ADR|PROJ" in msg


def test_normalize_note_title_adds_prefix_and_next_seq(tmp_path: Path) -> None:
    cfg, _, _ = _make_env(tmp_path)
    facts = cfg.profile_dir / "20_LongTerm/Facts"
    (facts / "FACT-01-工作.md").write_text("---\ntype: fact\ntitle: 工作\n---\n", encoding="utf-8")
    (facts / "FACT-02-日常.md").write_text("---\ntype: fact\ntitle: 日常\n---\n", encoding="utf-8")

    # 自由标题 -> 下一个编号
    assert normalize_note_title(cfg.profile_dir, "fact", "地图之外文章v3按六段新架构落盘") == (
        "FACT-03-地图之外文章v3按六段新架构落盘"
    )
    # 已带合法前缀 -> 原样
    assert normalize_note_title(cfg.profile_dir, "fact", "FACT-07-已带前缀") == "FACT-07-已带前缀"
    # decision / project 各自编号
    assert normalize_note_title(cfg.profile_dir, "decision", "新决议") == "ADR-01-新决议"
    assert normalize_note_title(cfg.profile_dir, "project", "新项目") == "PROJ-01-新项目"
    # 非三类 -> 原样（如 state / entity）
    assert normalize_note_title(cfg.profile_dir, "state", "随便") == "随便"
    # 规范化结果必须通过硬校验
    validate_longterm_filename(
        f"20_LongTerm/Facts/{normalize_note_title(cfg.profile_dir, 'fact', '再一条')}.md"
    )


def test_write_note_primitive_keeps_free_title(tmp_path: Path) -> None:
    """底层 write_note 是原语：不拦自由标题（合规化由 MCP 入口负责）。"""
    cfg, tokens_path, _ = _make_env(tmp_path)
    svc = BrokerService(cfg, tokens_path=tokens_path)
    ident = AuthIdentity(client_id="hermes", domain="work", can_casual=True)

    res = svc.write_note(
        {"type": "fact", "title": "自由标题", "content": "正文"},
        identity=ident,
    )
    assert res["ok"] is True
    assert res["path"] == "20_LongTerm/Facts/自由标题.md"
    assert (cfg.profile_dir / res["path"]).exists()


def test_fact_section_root_routes_to_big_page(tmp_path: Path) -> None:
    """fact 没给 merge_into 时，按 section_key 首段并进三本大类页，不新建。"""
    from agentbrain.proactive_apply import _find_section_root_target

    cfg, _, _ = _make_env(tmp_path)
    facts = cfg.profile_dir / "20_LongTerm/Facts"
    (facts / "FACT-01-工作.md").write_text(
        "---\ntype: fact\ntitle: 工作\nproactive_owned: true\n---\n\n# 工作\n", encoding="utf-8"
    )
    (facts / "FACT-02-日常.md").write_text(
        "---\ntype: fact\ntitle: 日常\nproactive_owned: true\n---\n\n# 日常\n", encoding="utf-8"
    )

    assert _find_section_root_target(cfg, "fact", "工具.模型接入") == (
        "20_LongTerm/Facts/FACT-01-工作.md"
    )
    assert _find_section_root_target(cfg, "fact", "工作.汇报口径") == (
        "20_LongTerm/Facts/FACT-01-工作.md"
    )
    assert _find_section_root_target(cfg, "fact", "日常.作息") == (
        "20_LongTerm/Facts/FACT-02-日常.md"
    )
    # 非 fact 不路由
    assert _find_section_root_target(cfg, "decision", "工具.模型接入") is None
    # 首段不在映射表内则不猜，仍允许新建
    assert _find_section_root_target(cfg, "fact", "杂项.某方面") is None


def test_rename_rejects_invalid_longterm_target_name(tmp_path: Path) -> None:
    cfg, _, _ = _make_env(tmp_path)
    p = cfg.profile_dir / "20_LongTerm/Entities/STATE.md"
    p.write_text("---\ntype: state\ntitle: STATE\n---\n# STATE\n", encoding="utf-8")

    # 把白名单文件改名为不合规的普通名字必须被拦截
    with pytest.raises(BatchValidationError):
        rename_note(cfg, "20_LongTerm/Entities/STATE.md", "随便起个名字")
    assert p.exists()
