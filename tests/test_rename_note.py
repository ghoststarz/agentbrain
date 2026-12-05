"""笔记改名级联测试：改文件名、保留前缀编号、更新 title 与 aliases、三种链接替换、幂等与 dry-run。"""

from __future__ import annotations

from pathlib import Path

from agentbrain.cli import main
from agentbrain.config import AppConfig, BrokerConfig, MemoryConfig
from agentbrain.links import audit_links, rename_note
from agentbrain.parse import split_frontmatter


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
        "90_Archive/Decisions",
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


def _seed_notes(cfg: AppConfig) -> None:
    pdir = cfg.profile_dir
    (pdir / "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md").write_text(
        "---\n"
        "type: decision\n"
        "title: 记忆结构与目录契约\n"
        "aliases:\n"
        "- 历史别名\n"
        "---\n"
        "# 记忆结构与目录契约\n\n核心正文。\n",
        encoding="utf-8",
    )
    (pdir / "20_LongTerm/Facts/FACT-01-工作.md").write_text(
        "---\ntype: fact\ntitle: 工作\n---\n"
        "形式1：[[ADR-13-记忆结构与目录契约]]\n"
        "形式2：[[ADR-13-记忆结构与目录契约|目录契约]]\n"
        "形式3：[[ADR-13-记忆结构与目录契约#白名单]]\n"
        "形式4（title+锚点+别名）：[[记忆结构与目录契约#节1|看这里]]\n"
        "行内代码不动：`[[ADR-13-记忆结构与目录契约]]`\n",
        encoding="utf-8",
    )
    (pdir / "10_Working/HOT.md").write_text(
        "热记忆引用 [[记忆结构与目录契约]]。\n",
        encoding="utf-8",
    )
    (pdir / "30_Diary/Public/2026-12-05.md").write_text(
        "- [21:00:00] 改了 [[ADR-13-记忆结构与目录契约|十三号决策]]。\n",
        encoding="utf-8",
    )
    (pdir / "90_Archive/Decisions/ADR-02-旧决策.md").write_text(
        "---\ntype: decision\ntitle: 旧决策\n---\n被 [[ADR-13-记忆结构与目录契约#说明]] 取代。\n",
        encoding="utf-8",
    )


def test_rename_dry_run_makes_zero_disk_changes(tmp_path: Path, capsys) -> None:
    cfg = _make_vault(tmp_path)
    _seed_notes(cfg)
    pdir = cfg.profile_dir

    old_file = pdir / "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md"
    fact_file = pdir / "20_LongTerm/Facts/FACT-01-工作.md"
    before_fact = fact_file.read_text(encoding="utf-8")

    rc = main(
        [
            "--config",
            str(cfg.broker_config_path),
            "rename",
            "ADR-13-记忆结构与目录契约",
            "--to",
            "新版目录契约",
            "--dry-run",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "ADR-13-新版目录契约.md" in out
    assert "link_updates: 7" in out
    assert old_file.exists()
    assert not (pdir / "20_LongTerm/Decisions/ADR-13-新版目录契约.md").exists()
    assert fact_file.read_text(encoding="utf-8") == before_fact


def test_rename_cascades_all_forms_appends_aliases_and_is_idempotent(tmp_path: Path) -> None:
    cfg = _make_vault(tmp_path)
    _seed_notes(cfg)
    pdir = cfg.profile_dir

    res1 = rename_note(cfg, "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md", "新版目录契约")
    assert res1["no_op"] is False
    assert res1["file_renamed"] is True
    assert res1["new_path"] == "20_LongTerm/Decisions/ADR-13-新版目录契约.md"

    old_file = pdir / "20_LongTerm/Decisions/ADR-13-记忆结构与目录契约.md"
    new_file = pdir / "20_LongTerm/Decisions/ADR-13-新版目录契约.md"
    assert not old_file.exists()
    assert new_file.exists()

    new_raw = new_file.read_text(encoding="utf-8")
    # aliases 必须是块格式且保留已有值并追加旧 title 与旧 stem
    assert "aliases:\n- 历史别名\n- 记忆结构与目录契约\n- ADR-13-记忆结构与目录契约\n" in new_raw
    fm, _ = split_frontmatter(new_raw)
    assert fm["title"] == "新版目录契约"
    assert fm["aliases"] == ["历史别名", "记忆结构与目录契约", "ADR-13-记忆结构与目录契约"]

    # 检查三种链接形式替换 + 行内代码保持不动
    fact_text = (pdir / "20_LongTerm/Facts/FACT-01-工作.md").read_text(encoding="utf-8")
    assert "形式1：[[ADR-13-新版目录契约]]" in fact_text
    assert "形式2：[[ADR-13-新版目录契约|目录契约]]" in fact_text
    assert "形式3：[[ADR-13-新版目录契约#白名单]]" in fact_text
    assert "形式4（title+锚点+别名）：[[ADR-13-新版目录契约#节1|看这里]]" in fact_text
    assert "行内代码不动：`[[ADR-13-记忆结构与目录契约]]`" in fact_text

    # 检查 10_Working / 30_Diary / 90_Archive 均已级联
    assert "[[ADR-13-新版目录契约]]" in (pdir / "10_Working/HOT.md").read_text(encoding="utf-8")
    assert "[[ADR-13-新版目录契约|十三号决策]]" in (
        pdir / "30_Diary/Public/2026-12-05.md"
    ).read_text(encoding="utf-8")
    assert "[[ADR-13-新版目录契约#说明]]" in (
        pdir / "90_Archive/Decisions/ADR-02-旧决策.md"
    ).read_text(encoding="utf-8")

    # 改名后全库 0 断链
    assert audit_links(cfg) == []

    # 幂等性：用同一旧名再次执行 rename，必须为 no-op 且零写入
    mtime_before = new_file.stat().st_mtime_ns
    content_before = new_file.read_text(encoding="utf-8")
    res2 = rename_note(cfg, "ADR-13-记忆结构与目录契约", "新版目录契约")
    assert res2["no_op"] is True
    assert res2["link_updates"] == []
    assert new_file.stat().st_mtime_ns == mtime_before
    assert new_file.read_text(encoding="utf-8") == content_before
