"""链接审计测试：alias 解析、行内代码跳过、围栏代码块跳过、near-miss 建议、CLI 与 doctor。"""

from __future__ import annotations

from pathlib import Path

from agentbrain.cli import main
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig
from agentbrain.links import audit_links, note_index


def _make_vault(tmp_path: Path) -> AppConfig:
    vault_root = tmp_path / "vault"
    profile_dir = vault_root / "profiles" / "lily"
    for sub in (
        "10_Working",
        "20_LongTerm/Facts",
        "20_LongTerm/Decisions",
        "20_LongTerm/Entities",
        "20_LongTerm/Projects",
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
    broker_yaml = tmp_path / "broker.yaml"
    broker_yaml.write_text(
        f"vault_root: {vault_root.as_posix()}\n"
        f"soul_path: {soul.as_posix()}\n"
        f"index_dir: {(runtime / 'index').as_posix()}\n"
        f"rev_dir: {(runtime / 'rev').as_posix()}\n"
        f"state_dir: {(runtime / 'state').as_posix()}\n"
        f"audit_dir: {(runtime / 'audit').as_posix()}\n"
        f"log_dir: {(runtime / 'logs').as_posix()}\n"
        f"agy_rules_path: {(tmp_path / 'GEMINI.md').as_posix()}\n",
        encoding="utf-8",
    )
    return AppConfig(
        broker=broker,
        memory=MemoryConfig(profile="lily"),
        broker_config_path=broker_yaml,
        memory_config_path=profile_dir / "memory.yaml",
    )


def test_note_index_and_alias_resolution_case_insensitive(tmp_path: Path) -> None:
    cfg = _make_vault(tmp_path)
    pdir = cfg.profile_dir

    (pdir / "20_LongTerm/Decisions/ADR-01-记忆架构.md").write_text(
        "---\n"
        "type: decision\n"
        "title: 记忆架构\n"
        "aliases:\n"
        "- Old-Arch-Alias\n"
        "- 旧架构别名\n"
        "---\n"
        "# 记忆架构\n\n正文。\n",
        encoding="utf-8",
    )
    (pdir / "20_LongTerm/Facts/FACT-01-工作.md").write_text(
        "---\n"
        "type: fact\n"
        "title: 工作\n"
        "---\n"
        "引用 stem：[[ADR-01-记忆架构]]\n"
        "引用 title：[[记忆架构]]\n"
        "引用大小写不同的 alias：[[old-arch-alias]] 与 [[旧架构别名|别名展示]]\n",
        encoding="utf-8",
    )

    idx = note_index(pdir)
    assert idx["adr-01-记忆架构"] == "20_LongTerm/Decisions/ADR-01-记忆架构.md"
    assert idx["记忆架构"] == "20_LongTerm/Decisions/ADR-01-记忆架构.md"
    assert idx["old-arch-alias"] == "20_LongTerm/Decisions/ADR-01-记忆架构.md"
    assert idx["旧架构别名"] == "20_LongTerm/Decisions/ADR-01-记忆架构.md"

    assert audit_links(cfg) == []


def test_audit_skips_inline_and_fenced_code_blocks(tmp_path: Path) -> None:
    cfg = _make_vault(tmp_path)
    pdir = cfg.profile_dir

    (pdir / "20_LongTerm/Facts/FACT-01-示例.md").write_text(
        "---\n"
        "type: fact\n"
        "title: 示例\n"
        "---\n"
        "行内代码 `[[行内假链接]]` 和双反引号 ``[[也是假链接]]`` 都不算。\n"
        "\n"
        "```markdown\n"
        "围栏反引号里的 [[围栏假链接1]] 不算。\n"
        "```\n"
        "\n"
        "~~~text\n"
        "波浪号围栏里的 [[围栏假链接2]] 也不算。\n"
        "~~~\n"
        "\n"
        "真正的断链：[[真实悬空目标]]\n",
        encoding="utf-8",
    )

    dangling = audit_links(cfg)
    assert len(dangling) == 1
    assert dangling[0]["src"] == "20_LongTerm/Facts/FACT-01-示例.md"
    assert dangling[0]["target"] == "真实悬空目标"
    assert dangling[0]["line"] == 15


def test_audit_near_miss_suggestions_and_cli_exit_codes(tmp_path: Path, capsys) -> None:
    cfg = _make_vault(tmp_path)
    pdir = cfg.profile_dir

    (pdir / "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md").write_text(
        "---\ntype: decision\ntitle: 记忆结构与目录契约\n---\n# 记忆结构与目录契约\n",
        encoding="utf-8",
    )
    (pdir / "20_LongTerm/Facts/FACT-01-工作.md").write_text(
        "---\ntype: fact\ntitle: 工作\n---\n"
        "近似拼写错误：[[ADR-13-记忆结构与目录]]\n"
        "完全无关：[[zzzzzzzzzz_nonexistent_xyz]]\n",
        encoding="utf-8",
    )

    dangling = audit_links(cfg)
    assert len(dangling) == 2

    near_item = next(d for d in dangling if d["target"] == "ADR-13-记忆结构与目录")
    assert "ADR-13-记忆结构与目录契约" in near_item["suggestion"]

    far_item = next(d for d in dangling if d["target"] == "zzzzzzzzzz_nonexistent_xyz")
    assert far_item["suggestion"] == []

    # CLI links check 有断链返回 1
    rc_bad = main(["--config", str(cfg.broker_config_path), "links", "check", "--profile", "lily"])
    assert rc_bad == 1
    out_bad = capsys.readouterr().out
    assert "ADR-13-记忆结构与目录" in out_bad

    # doctor 输出含 dangling_links: 2
    rc_doc = main(["--config", str(cfg.broker_config_path), "doctor"])
    assert rc_doc == 0
    out_doc = capsys.readouterr().out
    assert "dangling_links: 2" in out_doc

    # 修复断链后 CLI links check 返回 0
    (pdir / "20_LongTerm/Facts/FACT-01-工作.md").write_text(
        "---\ntype: fact\ntitle: 工作\n---\n[[ADR-13-记忆结构与目录契约]]\n",
        encoding="utf-8",
    )
    rc_ok = main(["--config", str(cfg.broker_config_path), "links", "check", "--profile", "lily"])
    assert rc_ok == 0
    assert "0 dangling links" in capsys.readouterr().out
