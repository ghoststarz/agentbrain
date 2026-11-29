"""路径可移植性回归：仓库里不许出现别人的机器路径，配置里的运行时目录必须可省略。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentbrain.config import (
    default_broker_config_path,
    default_runtime_root,
    load_broker_config,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

# 用拼接构造，避免本文件自己命中下面的扫描规则。
_AUTHOR_PATH_PATTERNS = [
    "D:" + r"[\\/]Files[\\/]warehouse",
    "E:" + r"[\\/]Code[\\/]mem-broker",
    "C:" + r"[\\/]Users[\\/]Ghoststar",
    "/home/" + "ghoststar",
    "/mnt/" + "d/",
]

_SCAN_SUFFIXES = {".py", ".ps1", ".vbs", ".yaml", ".yml", ".md", ".toml", ".json", ".example", ".cfg", ".txt"}
_SCAN_SKIP_DIRS = {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache", "build", "dist"}


def _tracked_text_files() -> list[Path]:
    """只扫 git 跟踪的文本文件——这才是"仓库里的绝对路径"的定义。

    本地未跟踪的草稿（_handoff 等）不算：它们本来就不该被提交。
    """
    import subprocess

    try:
        raw = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        # 没有 git（例如从 tarball 安装）时退化为全量扫描
        return [
            p
            for p in REPO_ROOT.rglob("*")
            if p.is_file()
            and not any(part in _SCAN_SKIP_DIRS for part in p.parts)
            and (p.suffix.lower() in _SCAN_SUFFIXES or p.name == "broker.yaml.example")
        ]

    out: list[Path] = []
    for rel in raw.decode("utf-8", errors="ignore").split("\0"):
        if not rel:
            continue
        path = REPO_ROOT / rel
        if path.suffix.lower() not in _SCAN_SUFFIXES and path.name != "broker.yaml.example":
            continue
        if path.is_file():
            out.append(path)
    return out


def test_repo_contains_no_author_machine_paths() -> None:
    offenders: list[str] = []
    for path in _tracked_text_files():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for idx, line in enumerate(text.splitlines(), start=1):
            for pat in _AUTHOR_PATH_PATTERNS:
                if re.search(pat, line):
                    offenders.append(f"{path.relative_to(REPO_ROOT)}:{idx}: {line.strip()[:120]}")
    assert not offenders, "仓库里出现了作者机器路径：\n" + "\n".join(offenders)


def test_runtime_root_prefers_agentbrain_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTBRAIN_HOME", str(tmp_path / "custom"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    assert default_runtime_root() == tmp_path / "custom"
    assert default_broker_config_path() == tmp_path / "custom" / "broker.yaml"


def test_runtime_root_uses_locallocalappdata_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTBRAIN_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert default_runtime_root() == tmp_path / "localappdata" / "agentbrain"


def test_runtime_root_uses_xdg_on_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTBRAIN_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert default_runtime_root() == tmp_path / "xdg" / "agentbrain"


def test_runtime_root_falls_back_to_home_local_share(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTBRAIN_HOME", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert default_runtime_root() == Path.home() / ".local" / "share" / "agentbrain"


def test_runtime_dirs_are_optional_in_broker_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """最小 broker.yaml 只写 vault_root 也应能加载，运行时目录落在 runtime root 下。"""
    monkeypatch.setenv("AGENTBRAIN_HOME", str(tmp_path / "runtime"))
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg_path = tmp_path / "broker.yaml"
    cfg_path.write_text(f'vault_root: "{vault.as_posix()}"\nport: 19001\n', encoding="utf-8")

    broker, _ = load_broker_config(cfg_path)

    runtime = (tmp_path / "runtime").resolve()
    assert broker.vault_root == vault.resolve()
    assert broker.index_dir == runtime / "index"
    assert broker.rev_dir == runtime / "rev"
    assert broker.state_dir == runtime / "state"
    assert broker.audit_dir == runtime / "audit"
    assert broker.log_dir == runtime / "logs"
    # soul_path 省略时不应报错，只是没有可注入的人格
    assert broker.soul_path is None


def test_explicit_runtime_dirs_win_over_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTBRAIN_HOME", str(tmp_path / "runtime"))
    vault = tmp_path / "vault"
    vault.mkdir()
    cfg_path = tmp_path / "broker.yaml"
    cfg_path.write_text(
        "\n".join(
            [
                f'vault_root: "{vault.as_posix()}"',
                f'index_dir: "{(tmp_path / "idx").as_posix()}"',
                f'state_dir: "{(tmp_path / "st").as_posix()}"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    broker, _ = load_broker_config(cfg_path)

    assert broker.index_dir == (tmp_path / "idx").resolve()
    assert broker.state_dir == (tmp_path / "st").resolve()
    # 未显式写的仍然走默认
    assert broker.log_dir == (tmp_path / "runtime").resolve() / "logs"


def _make_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_broker: str = "") -> Path:
    monkeypatch.setenv("AGENTBRAIN_HOME", str(tmp_path / "runtime"))
    vault = tmp_path / "vault"
    (vault / "profiles" / "demo").mkdir(parents=True)
    (vault / "profiles" / "demo" / "memory.yaml").write_text(
        "schema: 1\nprofile: demo\nidentity: {mode: pointer}\n", encoding="utf-8"
    )
    cfg_path = tmp_path / "broker.yaml"
    cfg_path.write_text(f'vault_root: "{vault.as_posix()}"\n' + extra_broker, encoding="utf-8")
    return cfg_path


def test_profile_is_detected_from_single_domain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """只有一个记忆域时不用 --profile，仓库里也不该写死任何人的 profile 名。"""
    cfg = _make_config(tmp_path, monkeypatch)
    monkeypatch.delenv("AGENTBRAIN_PROFILE", raising=False)
    from agentbrain.config import load_config

    app = load_config(cfg)
    assert app.memory.profile == "demo"


def test_profile_env_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_config(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENTBRAIN_PROFILE", "demo")
    from agentbrain.config import load_config

    assert load_config(cfg).memory.profile == "demo"


def test_agy_rules_not_written_without_soul(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """没有人格指针时不许覆盖用户主目录的 GEMINI.md。"""
    cfg = _make_config(tmp_path, monkeypatch, extra_broker=f'agy_rules_path: "{(tmp_path / "GEMINI.md").as_posix()}"\n')
    from agentbrain.agy_rules import sync_agy_rules
    from agentbrain.config import load_config

    app = load_config(cfg)
    result = sync_agy_rules(app)
    assert result["skipped"] is True
    assert result.get("reason") == "soul_missing"
    assert not (tmp_path / "GEMINI.md").exists()
