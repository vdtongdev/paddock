"""Tests for the unified `paddock` CLI, installer, bundle fallback, updater, and wrappers."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.error
from typing import Any

import pytest

import paddock
from paddock import cli, installer, updater, version
from scripts import install as install_script
from scripts import models as models_script

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _isolate_paddock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests isolated from host environment variables."""
    monkeypatch.delenv("PADDOCK_HOME", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def _copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".pytest_cache"),
    )


def _build_bundle_tree(bundle_root: Path) -> Path:
    """Create a standalone wheel-style `_bundle/` tree outside any git repository."""
    _copy_tree(REPO_ROOT / "core", bundle_root / "core")
    _copy_tree(REPO_ROOT / "platforms" / "antigravity", bundle_root / "platforms" / "antigravity")
    _copy_tree(REPO_ROOT / "platforms" / "claude", bundle_root / "platforms" / "claude")
    marketplace_dst = bundle_root / ".claude-plugin" / "marketplace.json"
    marketplace_dst.parent.mkdir(parents=True, exist_ok=True)
    marketplace_dst.write_text(
        (REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return bundle_root


def _install_fake_claude_plugin(home_dir: Path, *, version: str = paddock.__version__) -> Path:
    """Create an installed Claude Code plugin cache entry and `installed_plugins.json`."""
    plugins_dir = home_dir / ".claude" / "plugins"
    installed_plugin = plugins_dir / "cache" / "paddock" / "paddock" / version
    (installed_plugin / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (installed_plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "paddock", "version": version}) + "\n",
        encoding="utf-8",
    )
    (installed_plugin / "agents").mkdir(parents=True, exist_ok=True)
    (installed_plugin / "agents" / "implementer.md").write_text("placeholder\n", encoding="utf-8")
    (plugins_dir / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"paddock@paddock": [{"installPath": str(installed_plugin)}]}}),
        encoding="utf-8",
    )
    return installed_plugin


def _completed(
    args: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _patch_fake_bundle_module_location(
    monkeypatch: pytest.MonkeyPatch,
    site_root: Path,
) -> Path:
    """Point `installer.__file__` at a simulated installed package containing `_bundle/`."""
    pkg_dir = site_root / "paddock"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    bundle_root = _build_bundle_tree(pkg_dir / "_bundle")
    monkeypatch.setattr(installer, "__file__", str(pkg_dir / "installer.py"))
    return bundle_root


def test_version_and_status_repo_and_bundle_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = cli.main(["--version"])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.strip() == f"paddock {paddock.__version__}"

    fake_home = tmp_path / "home"
    work_dir = tmp_path / "work"
    fake_home.mkdir()
    work_dir.mkdir()

    # Repo mode status --json
    assert cli.main(["status", "--cwd", str(work_dir), "--home", str(fake_home), "--json"]) == 0
    repo_status = json.loads(capsys.readouterr().out)
    assert repo_status["version"] == paddock.__version__
    assert repo_status["source_mode"] == "repo"
    assert Path(repo_status["source_root"]).resolve() == REPO_ROOT.resolve()
    assert Path(repo_status["home_dir"]).resolve() == fake_home.resolve()
    assert repo_status["platforms"]["antigravity"]["installed"] is False
    assert repo_status["platforms"]["claude"]["installed"] is False
    assert set(repo_status["tools"]) == {"uv", "claude", "git", "gh"}
    assert "preset" in repo_status["models"]

    # Installed plugin + global models.json show up in human-readable text output too
    assert installer.source_mode(REPO_ROOT) == "repo"
    (fake_home / ".paddock").mkdir()
    (fake_home / ".paddock" / "models.json").write_text(
        json.dumps({"schema_version": 1, "preset": "quality"}),
        encoding="utf-8",
    )
    (fake_home / ".gemini" / "config" / "plugins" / "paddock").mkdir(parents=True)
    (fake_home / ".gemini" / "config" / "plugins" / "paddock" / "plugin.json").write_text(
        json.dumps({"name": "paddock", "version": paddock.__version__}),
        encoding="utf-8",
    )
    _install_fake_claude_plugin(fake_home)

    assert cli.main(["status", "--cwd", str(work_dir), "--home", str(fake_home)]) == 0
    text_status = capsys.readouterr().out
    assert f"paddock {paddock.__version__} (source: repo" in text_status
    assert f"installed (v{paddock.__version__})" in text_status
    assert "preset:  quality" in text_status

    # Real _bundle/ mode resolution via simulated site-packages layout
    bundle_root = _patch_fake_bundle_module_location(monkeypatch, tmp_path / "site-packages")
    assert installer.source_mode(bundle_root) == "bundle"
    assert cli.main(["status", "--cwd", str(work_dir), "--home", str(fake_home), "--json"]) == 0
    bundle_status = json.loads(capsys.readouterr().out)
    assert bundle_status["version"] == paddock.__version__
    assert bundle_status["source_mode"] == "bundle"
    assert Path(bundle_status["source_root"]).resolve() == bundle_root.resolve()


def test_install_auto_detection_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Neither detected -> guidance message and exit 0
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)

    assert cli.main(["install", "--home", str(empty_home)]) == 0
    out_none = capsys.readouterr().out
    assert "No supported platforms detected" in out_none
    assert "paddock install antigravity" in out_none
    assert "paddock install claude" in out_none

    assert cli.main(["install", "--home", str(empty_home), "--json"]) == 0
    json_none = json.loads(capsys.readouterr().out)
    assert json_none["detected"] is False
    assert json_none["auto_detected"] is True
    assert json_none["platforms"] == []

    # 2. Antigravity-only
    agy_home = tmp_path / "agy_home"
    (agy_home / ".gemini").mkdir(parents=True)
    assert cli.main(["install", "--home", str(agy_home), "--json"]) == 0
    json_agy = json.loads(capsys.readouterr().out)
    assert json_agy["detected"] is True
    assert json_agy["auto_detected"] is True
    assert json_agy["platforms"] == ["antigravity"]
    assert (agy_home / ".gemini" / "config" / "plugins" / "paddock" / "plugin.json").is_file()
    assert (
        agy_home / ".gemini" / "config" / "plugins" / "paddock" / "agents" / "paddock-implementer.md"
    ).is_file()
    assert not (agy_home / ".claude").exists()

    # 3. Claude-only (detected via claude CLI on PATH, without ~/.claude directory)
    claude_path_home = tmp_path / "claude_path_home"
    claude_path_home.mkdir()
    monkeypatch.setattr(
        installer.shutil,
        "which",
        lambda name: "/usr/bin/claude" if name == "claude" else None,
    )
    assert installer.detect_platforms(claude_path_home) == ["claude"]

    calls: list[list[str]] = []

    def _fake_claude_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        assert kwargs.get("shell") is False
        return _completed(args, returncode=0)

    monkeypatch.setattr(installer.subprocess, "run", _fake_claude_run)
    assert cli.main(["install", "--home", str(claude_path_home), "--json"]) == 0
    json_claude = json.loads(capsys.readouterr().out)
    assert json_claude["platforms"] == ["claude"]
    assert json_claude["auto_detected"] is True
    assert not (claude_path_home / ".gemini").exists()
    assert calls == [
        ["/usr/bin/claude", "plugin", "marketplace", "add", "vdtongdev/paddock"],
        ["/usr/bin/claude", "plugin", "install", "paddock@paddock"],
    ]

    # 4. Both detected
    calls.clear()
    both_home = tmp_path / "both_home"
    (both_home / ".gemini").mkdir(parents=True)
    (both_home / ".claude").mkdir(parents=True)
    assert cli.main(["install", "--home", str(both_home), "--json"]) == 0
    json_both = json.loads(capsys.readouterr().out)
    assert json_both["platforms"] == ["antigravity", "claude"]
    assert json_both["auto_detected"] is True
    assert (both_home / ".gemini" / "config" / "plugins" / "paddock" / "plugin.json").is_file()
    assert calls == [
        ["/usr/bin/claude", "plugin", "marketplace", "add", "vdtongdev/paddock"],
        ["/usr/bin/claude", "plugin", "install", "paddock@paddock"],
    ]

    # Conflicting positional vs --platform flag is rejected
    assert cli.main(["install", "antigravity", "--platform", "claude", "--home", str(both_home)]) == 1
    assert "Conflicting platform arguments" in capsys.readouterr().err


def test_install_claude_marketplace_execution_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".paddock").mkdir(parents=True)
    (fake_home / ".paddock" / "models.json").write_text(
        json.dumps({"schema_version": 1, "preset": "quality"}),
        encoding="utf-8",
    )

    claude_bin = "/mock/bin/claude"
    monkeypatch.setattr(
        installer.shutil,
        "which",
        lambda name: claude_bin if name == "claude" else None,
    )

    recorded: list[tuple[list[str], dict[str, Any]]] = []
    installed_plugin_holder: dict[str, Path] = {}

    def _run_fresh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((list(args), dict(kwargs)))
        if args[1:4] == ["plugin", "install", "paddock@paddock"]:
            installed_plugin_holder["path"] = _install_fake_claude_plugin(fake_home)
        return _completed(args, returncode=0)

    monkeypatch.setattr(installer.subprocess, "run", _run_fresh)
    assert cli.main(["install", "claude", "--home", str(fake_home)]) == 0
    out = capsys.readouterr().out
    assert "Registered Claude Code marketplace (vdtongdev/paddock)" in out
    assert "Installed Claude Code plugin (paddock@paddock)" in out
    assert "Applied Claude Code agents" in out

    assert [cmd for cmd, _ in recorded] == [
        [claude_bin, "plugin", "marketplace", "add", "vdtongdev/paddock"],
        [claude_bin, "plugin", "install", "paddock@paddock"],
    ]
    expected_home = str(fake_home.resolve())
    for _, kwargs in recorded:
        assert kwargs["shell"] is False
        assert kwargs["env"]["HOME"] == expected_home
        assert kwargs["env"]["USERPROFILE"] == expected_home

    installed_impl = (installed_plugin_holder["path"] / "agents" / "implementer.md").read_text(
        encoding="utf-8"
    )
    installed_ui = (installed_plugin_holder["path"] / "agents" / "ui.md").read_text(
        encoding="utf-8"
    )
    assert "\nmodel: opus\n" in installed_impl
    assert "\neffort: medium\n" in installed_impl
    assert "\neffort: high\n" in installed_ui

    # Fallback to `marketplace update paddock` and `plugin update paddock@paddock` when already registered
    fresh_home2 = tmp_path / "home2"
    fresh_home2.mkdir()
    recorded.clear()

    def _run_already_registered(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded.append((list(args), dict(kwargs)))
        if args[1:4] == ["plugin", "marketplace", "add"]:
            return _completed(args, returncode=1, stderr="Marketplace 'paddock' already exists")
        if args[1:4] == ["plugin", "install", "paddock@paddock"]:
            return _completed(args, returncode=1, stdout="Plugin paddock@paddock is already installed")
        return _completed(args, returncode=0)

    monkeypatch.setattr(installer.subprocess, "run", _run_already_registered)
    assert cli.main(["install", "claude", "--home", str(fresh_home2)]) == 0
    out_upd = capsys.readouterr().out
    assert "Updated Claude Code marketplace (paddock)" in out_upd
    assert "Updated Claude Code plugin (paddock@paddock)" in out_upd
    assert [cmd for cmd, _ in recorded] == [
        [claude_bin, "plugin", "marketplace", "add", "vdtongdev/paddock"],
        [claude_bin, "plugin", "marketplace", "update", "paddock"],
        [claude_bin, "plugin", "install", "paddock@paddock"],
        [claude_bin, "plugin", "update", "paddock@paddock"],
    ]
    expected_home2 = str(fresh_home2.resolve())
    for _, kwargs in recorded:
        assert kwargs["shell"] is False
        assert kwargs["env"]["HOME"] == expected_home2
        assert kwargs["env"]["USERPROFILE"] == expected_home2

    # --dry-run never invokes subprocess.run even when `claude` is on PATH
    def _forbid_subprocess(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"subprocess.run must not be invoked here: {args!r}")

    monkeypatch.setattr(installer.subprocess, "run", _forbid_subprocess)
    assert cli.main(["install", "claude", "--home", str(fresh_home2), "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "[dry-run] run: claude plugin marketplace add vdtongdev/paddock" in dry_out
    assert "[dry-run] run: claude plugin install paddock@paddock" in dry_out

    # Missing `claude` CLI prints copy-paste commands without invoking subprocess.run
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)
    assert cli.main(["install", "claude", "--home", str(fresh_home2)]) == 0
    missing_out = capsys.readouterr().out
    assert "claude plugin marketplace add vdtongdev/paddock" in missing_out
    assert "claude plugin install paddock@paddock" in missing_out


def test_uninstall_both_platforms_dry_run_and_real_preserves_paddock_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    agy_plugin = fake_home / ".gemini" / "config" / "plugins" / "paddock"
    agy_plugin.mkdir(parents=True)
    (agy_plugin / "plugin.json").write_text('{"name":"paddock"}\n', encoding="utf-8")

    cfg_json = fake_home / ".gemini" / "config" / "config.json"
    cfg_json.write_text('{"sentinel": true}\n', encoding="utf-8")

    (fake_home / ".claude").mkdir(parents=True)

    paddock_dir = fake_home / ".paddock"
    mem_file = paddock_dir / "memory" / "global" / "keep.md"
    mem_file.parent.mkdir(parents=True)
    mem_file.write_text("---\nid: keep\n---\nImportant user memory.\n", encoding="utf-8")
    models_file = paddock_dir / "models.json"
    models_file.write_text('{"schema_version": 1, "preset": "quality"}\n', encoding="utf-8")

    claude_bin = "/mock/bin/claude"
    monkeypatch.setattr(
        installer.shutil,
        "which",
        lambda name: claude_bin if name == "claude" else None,
    )

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError(f"subprocess.run must not run on --dry-run: {args!r}")

    monkeypatch.setattr(installer.subprocess, "run", _forbid_subprocess)
    assert cli.main(["uninstall", "all", "--home", str(fake_home), "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "[dry-run] remove" in dry_out
    assert "claude plugin uninstall paddock@paddock" in dry_out
    assert agy_plugin.is_dir()

    uninstall_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _run_uninstall(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        uninstall_calls.append((list(args), dict(kwargs)))
        return _completed(args, returncode=0)

    monkeypatch.setattr(installer.subprocess, "run", _run_uninstall)
    assert cli.main(["uninstall", "all", "--home", str(fake_home)]) == 0
    real_out = capsys.readouterr().out
    assert f"Removed {agy_plugin.resolve()}" in real_out
    assert "Uninstalled Claude Code plugin paddock@paddock" in real_out
    assert not agy_plugin.exists()
    assert uninstall_calls == [([claude_bin, "plugin", "uninstall", "paddock@paddock"], uninstall_calls[0][1])]
    assert uninstall_calls[0][1]["shell"] is False
    assert uninstall_calls[0][1]["env"]["HOME"] == str(fake_home.resolve())
    assert uninstall_calls[0][1]["env"]["USERPROFILE"] == str(fake_home.resolve())

    # ~/.paddock/memory, ~/.paddock/models.json, and ~/.gemini/config/config.json remain intact
    assert mem_file.read_text(encoding="utf-8") == "---\nid: keep\n---\nImportant user memory.\n"
    assert models_file.read_text(encoding="utf-8") == '{"schema_version": 1, "preset": "quality"}\n'
    assert cfg_json.read_text(encoding="utf-8") == '{"sentinel": true}\n'

    # Missing claude CLI on uninstall prints fallback command instead of failing
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)
    assert cli.main(["uninstall", "claude", "--home", str(fake_home)]) == 0
    assert "claude plugin uninstall paddock@paddock" in capsys.readouterr().out


def test_models_delegation_and_memory_absent_from_public_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paddock_home = tmp_path / "paddock_home"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))

    assert cli.main(["models", "show", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["effective_preset"] == "balanced"
    assert set(payload["platforms"]) >= {"antigravity", "claude"}

    assert cli.main(["models", "--help"]) == 0
    models_help = capsys.readouterr().out
    assert "show" in models_help
    assert "runner-list" in models_help
    assert "runner-add" in models_help

    # `paddock models runner-list` and `paddock models runner-add` delegate to models.py
    assert cli.main(["models", "runner-list", "--cwd", str(work_dir), "--json"]) == 0
    empty_runners = json.loads(capsys.readouterr().out)
    assert empty_runners["schema_version"] == 1
    assert empty_runners["runners"] == {}

    assert cli.main(["models", "runner-list", "--cwd", str(work_dir)]) == 0
    empty_text = capsys.readouterr().out
    assert "Paddock External Runners" in empty_text
    assert "(none configured)" in empty_text

    assert (
        cli.main(
            [
                "models",
                "runner-add",
                "svisor-dsh",
                "--adapter",
                "dsh",
                "--binary",
                "dsh",
                "--profile",
                "headless",
                "--api-key-env",
                "SVISOR_API_KEY",
                "--extra-env",
                "SVISOR_BASE_URL",
                "--timeout",
                "120",
                "--on-error",
                "fallback_native",
                "--allow-git-mode",
                "--scope",
                "project",
                "--cwd",
                str(work_dir),
                "--json",
            ]
        )
        == 0
    )
    add_payload = json.loads(capsys.readouterr().out)
    assert add_payload["action"] == "runner-add"
    assert add_payload["scope"] == "project"
    assert add_payload["name"] == "svisor-dsh"
    assert add_payload["runner"] == {
        "adapter": "dsh",
        "binary": "dsh",
        "profile": "headless",
        "api_key_env": "SVISOR_API_KEY",
        "extra_env_passthrough": ["SVISOR_BASE_URL"],
        "timeout_seconds": 120,
        "on_error": "fallback_native",
        "allow_git_mode": True,
    }

    assert cli.main(["models", "runner-list", "--cwd", str(work_dir), "--json"]) == 0
    listed_json = json.loads(capsys.readouterr().out)
    assert listed_json["schema_version"] == 2
    assert listed_json["sources"] == {"svisor-dsh": "project"}
    assert listed_json["runners"]["svisor-dsh"]["api_key_env"] == "SVISOR_API_KEY"

    assert cli.main(["models", "runner-list", "--cwd", str(work_dir)]) == 0
    listed_text = capsys.readouterr().out
    assert "svisor-dsh" in listed_text
    assert "SVISOR_API_KEY" in listed_text
    assert "fallback_native" in listed_text
    assert "project" in listed_text

    assert cli.main(["models", "runner-add", "native", "--cwd", str(work_dir)]) == 1
    assert "error:" in capsys.readouterr().err

    # `paddock memory` must fail and never appear among public CLI commands
    parser = cli._build_parser()
    sub_actions = [
        action for action in parser._actions if hasattr(action, "choices") and isinstance(action.choices, dict)
    ]
    assert len(sub_actions) == 1
    assert set(sub_actions[0].choices) == {"install", "uninstall", "update", "status", "models", "worktree"}
    assert "memory" not in sub_actions[0].choices

    assert cli.main(["memory"]) != 0
    err = capsys.readouterr().err
    assert "invalid choice: 'memory'" in err

    assert cli.main(["--help"]) == 0
    top_help = capsys.readouterr().out
    assert "{install,uninstall,update,status,models,worktree}" in top_help


def test_wheel_bundle_fallback_and_verify_bundle_integrity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site_root = tmp_path / "site-packages"
    bundle_root = _patch_fake_bundle_module_location(monkeypatch, site_root)
    assert not (bundle_root / "scripts" / "sync.py").exists()
    assert not (site_root / "scripts" / "sync.py").exists()

    # Valid bundle passes verify_bundle_integrity
    installer.verify_bundle_integrity(bundle_root)
    resolved_root, mode = installer.resolve_source_root()
    assert resolved_root == bundle_root.resolve()
    assert mode == "bundle"

    # Installing from _bundle/ must never import or invoke scripts/sync.py
    def _forbid_sync(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("scripts/sync.py must not be loaded in _bundle/ mode")

    monkeypatch.setattr(installer, "_load_sync_module", _forbid_sync)

    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)
    msgs = installer.install_antigravity(bundle_root, fake_home, dry_run=False)
    assert any("Installed Antigravity plugin" in m for m in msgs)
    installed_plugin = fake_home / ".gemini" / "config" / "plugins" / "paddock"
    assert (installed_plugin / "plugin.json").is_file()
    assert (installed_plugin / "agents" / "paddock-implementer.md").is_file()
    assert (installed_plugin / "scripts" / "paddock_core" / "runner.py").is_file()

    # install_targets auto-resolves _bundle/ outside any repo
    res = installer.install_targets(platform="antigravity", home_dir=fake_home)
    assert res["source_mode"] == "bundle"
    assert Path(res["source_root"]).resolve() == bundle_root.resolve()

    # verify_bundle_integrity catches missing required bundle files
    for rel_missing in (
        "platforms/antigravity/plugin.json",
        "platforms/antigravity/scripts/paddock_core/mcp_server.py",
        "platforms/antigravity/scripts/paddock_core/runner.py",
        "platforms/antigravity/scripts/paddock_core/worktree.py",
        "platforms/antigravity/scripts/paddock_core/worktree_mcp_server.py",
        "platforms/claude/.claude-plugin/plugin.json",
        ".claude-plugin/marketplace.json",
        "platforms/claude/scripts/paddock_core/agents.py",
        "platforms/claude/scripts/paddock_core/runner.py",
        "platforms/claude/scripts/paddock_core/worktree.py",
        "platforms/claude/scripts/paddock_core/worktree_mcp_server.py",
        "core/skills/paddock-models/SKILL.md",
    ):
        broken_bundle = _build_bundle_tree(tmp_path / f"broken_{rel_missing.replace('/', '_')}")
        (broken_bundle / rel_missing).unlink()
        with pytest.raises(FileNotFoundError, match="Incomplete Paddock bundle") as exc_info:
            installer.verify_bundle_integrity(broken_bundle)
        assert rel_missing in str(exc_info.value)

    # Missing core/agents/*.md is also caught
    no_agents_bundle = _build_bundle_tree(tmp_path / "broken_no_agents")
    for md in (no_agents_bundle / "core" / "agents").glob("*.md"):
        md.unlink()
    with pytest.raises(FileNotFoundError, match=r"core/agents/\*\.md"):
        installer.verify_bundle_integrity(no_agents_bundle)

    # install_antigravity checks required assets when scripts/sync.py is absent
    broken_agy = _build_bundle_tree(tmp_path / "broken_agy")
    (broken_agy / "platforms" / "antigravity" / "scripts" / "paddock_core" / "models.py").unlink()
    with pytest.raises(FileNotFoundError, match="Incomplete Paddock bundle"):
        installer.install_antigravity(broken_agy, fake_home, dry_run=False)

    # install_targets in bundle mode runs verify_bundle_integrity before installing
    broken_bundle_site = tmp_path / "broken_site"
    broken_active = _patch_fake_bundle_module_location(monkeypatch, broken_bundle_site)
    (broken_active / "platforms" / "claude" / "scripts" / "paddock_core" / "models.py").unlink()
    with pytest.raises(FileNotFoundError, match="Incomplete Paddock bundle"):
        installer.install_targets(platform="antigravity", home_dir=fake_home)


def test_update_check_upgrade_and_gh_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_requests: list[Any] = []
    (major, minor, _patch), _ = version.parse_semver(paddock.__version__)
    newer_tag = f"v{major}.{minor + 1}.0"
    fallback_tag = f"v{major}.{minor + 2}.0"

    def _fake_urlopen(req: Any, timeout: float = 15.0) -> _FakeHTTPResponse:
        captured_requests.append(req)
        return _FakeHTTPResponse({"tag_name": newer_tag})

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fake_urlopen)

    # --check with newer tag (no token)
    assert cli.main(["update", "--check", "--json"]) == 0
    check_data = json.loads(capsys.readouterr().out)
    assert check_data["status"] == "update-available"
    assert check_data["target_tag"] == newer_tag
    assert check_data["ref_source"] == "github-api"
    assert check_data["update_available"] is True
    assert captured_requests[0].full_url == updater.GITHUB_LATEST_RELEASE_API
    assert captured_requests[0].get_header("Authorization") is None

    # --check sends Bearer header when GITHUB_TOKEN is set
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_checkHeaderToken123")
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda req, timeout=15.0: (
            captured_requests.append(req)
            or _FakeHTTPResponse({"tag_name": f"v{paddock.__version__}"})
        ),
    )
    assert cli.main(["update", "--check", "--json"]) == 0
    up_to_date = json.loads(capsys.readouterr().out)
    assert up_to_date["status"] == "up-to-date"
    assert up_to_date["update_available"] is False
    assert captured_requests[-1].get_header("Authorization") == "Bearer ghp_checkHeaderToken123"
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    # Full upgrade via mocked urllib + uv + upgraded paddock binary
    monkeypatch.setattr(updater.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: f"/mock/bin/{name}" if name in ("uv", "paddock") else None,
    )
    upgrade_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _run_upgrade(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        upgrade_calls.append((list(args), dict(kwargs)))
        if Path(args[0]).name == "paddock":
            return _completed(args, returncode=0, stdout=json.dumps({"action": "install", "platforms": ["antigravity"]}))
        return _completed(args, returncode=0)

    monkeypatch.setattr(updater.subprocess, "run", _run_upgrade)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    assert cli.main(["update", "--home", str(fake_home), "--json"]) == 0
    upgrade_data = json.loads(capsys.readouterr().out)
    assert upgrade_data["status"] == "updated"
    assert upgrade_data["target_ref"] == newer_tag
    assert upgrade_data["plugin_install"] == {"action": "install", "platforms": ["antigravity"]}
    assert [cmd for cmd, _ in upgrade_calls] == [
        [
            "/mock/bin/uv",
            "tool",
            "install",
            "--force",
            f"git+https://github.com/vdtongdev/paddock.git@{newer_tag}",
        ],
        [
            "/mock/bin/paddock",
            "install",
            "--update",
            "--home",
            str(fake_home.resolve()),
            "--json",
        ],
    ]
    assert all(kwargs["shell"] is False for _, kwargs in upgrade_calls)

    # Fallback to `gh api` when urllib fails
    def _fail_urlopen(req: Any, timeout: float = 15.0) -> Any:
        raise urllib.error.URLError("rate limit exceeded")

    gh_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _run_gh(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append((list(args), dict(kwargs)))
        return _completed(args, returncode=0, stdout=json.dumps({"tag_name": fallback_tag}))

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fail_urlopen)
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: "/mock/bin/gh" if name == "gh" else None,
    )
    monkeypatch.setattr(updater.subprocess, "run", _run_gh)
    assert cli.main(["update", "--check", "--json"]) == 0
    gh_data = json.loads(capsys.readouterr().out)
    assert gh_data["target_tag"] == fallback_tag
    assert gh_data["ref_source"] == "gh-cli"
    assert gh_calls[0][0] == ["/mock/bin/gh", "api", "repos/vdtongdev/paddock/releases/latest"]
    assert gh_calls[0][1]["shell"] is False


def test_update_offline_error_sanitizes_tokens(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_a = "ghp_superSecretTokenValue123456"
    secret_b = "github_pat_anotherSecretValue7890"
    monkeypatch.setenv("GITHUB_TOKEN", secret_a)
    monkeypatch.setenv("GH_TOKEN", secret_b)

    def _fail_with_secret(req: Any, timeout: float = 15.0) -> Any:
        raise urllib.error.URLError(
            f"Authorization: Bearer {secret_a} failed with {secret_b}"
        )

    monkeypatch.setattr(updater.urllib.request, "urlopen", _fail_with_secret)
    monkeypatch.setattr(updater.shutil, "which", lambda _name: None)

    assert cli.main(["update", "--check"]) == 1
    cap1 = capsys.readouterr()
    assert secret_a not in cap1.out and secret_a not in cap1.err
    assert secret_b not in cap1.out and secret_b not in cap1.err
    assert "[REDACTED]" in cap1.err

    # Also test when `gh` fallback runs and echoes secrets
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: "/mock/bin/gh" if name == "gh" else None,
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda args, **kwargs: _completed(
            args,
            returncode=1,
            stderr=f"Bearer {secret_b} / {secret_a} denied",
        ),
    )
    assert cli.main(["update", "--check"]) == 1
    cap2 = capsys.readouterr()
    assert secret_a not in cap2.out and secret_a not in cap2.err
    assert secret_b not in cap2.out and secret_b not in cap2.err
    assert "[REDACTED]" in cap2.err


@pytest.mark.parametrize(
    "bad_tag",
    [
        "0.2.0",
        "v1.2",
        "bad;tag",
        "v0.2.0 && calc",
        "v0.2.0\nmain",
        "--config=evil",
        "v1.2.3-",
        "v1.2.3-a..b",
    ],
)
def test_update_rejects_invalid_version_tags(
    bad_tag: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("urlopen must not run")),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )

    assert cli.main(["update", f"--version={bad_tag}", "--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "Invalid release tag" in err or "Invalid empty prerelease identifier" in err


def test_update_main_dry_run_and_plugins_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)

    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("urlopen must not run")),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)

    # --main and --version are mutually exclusive
    assert cli.main(["update", "--main", "--version", "v0.2.0", "--dry-run"]) == 1
    assert "Cannot combine --version and --main" in capsys.readouterr().err

    # --main --dry-run
    assert cli.main(["update", "--main", "--dry-run", "--home", str(fake_home), "--json"]) == 0
    main_dry = json.loads(capsys.readouterr().out)
    assert main_dry["mode"] == "dry-run"
    assert main_dry["target_ref"] == "main"
    assert main_dry["ref_source"] == "main"
    assert any(
        "[dry-run] run: uv tool install --force git+https://github.com/vdtongdev/paddock.git@main" in m
        for m in main_dry["messages"]
    )
    assert not (fake_home / ".gemini" / "config" / "plugins" / "paddock").exists()

    # Valid prerelease --version --dry-run
    assert (
        cli.main(["update", "--version", "v1.2.3-rc.1", "--dry-run", "--home", str(fake_home), "--json"])
        == 0
    )
    ver_dry = json.loads(capsys.readouterr().out)
    assert ver_dry["target_ref"] == "v1.2.3-rc.1"

    # --plugins-only syncs plugins in-process without invoking uv or GitHub API
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: (_ for _ in ()).throw(AssertionError("uv must not be looked up"))
        if name == "uv"
        else None,
    )
    assert cli.main(["update", "--plugins-only", "--home", str(fake_home), "--json"]) == 0
    plugins_only_data = json.loads(capsys.readouterr().out)
    assert plugins_only_data["mode"] == "plugins-only"
    assert plugins_only_data["status"] == "updated"
    assert (fake_home / ".gemini" / "config" / "plugins" / "paddock" / "plugin.json").is_file()


@pytest.mark.parametrize(
    "lock_stderr",
    [
        "error: failed to replace file: Access is denied. (os error 5) [WinError 5]",
        "The process cannot access the file because it is being used by another process. (WinError 32)",
    ],
)
def test_update_windows_self_update_lock_leaves_plugins_untouched(
    lock_stderr: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)
    agy_plugin = fake_home / ".gemini" / "config" / "plugins" / "paddock"
    agy_plugin.mkdir(parents=True)
    sentinel_manifest = '{"name":"paddock","version":"0.1.0","sentinel":true}\n'
    (agy_plugin / "plugin.json").write_text(sentinel_manifest, encoding="utf-8")

    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: "C:\\uv\\uv.exe" if name == "uv" else None,
    )
    uv_calls: list[list[str]] = []

    def _run_locked_uv(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        uv_calls.append(list(args))
        return _completed(args, returncode=1, stderr=lock_stderr)

    monkeypatch.setattr(updater.subprocess, "run", _run_locked_uv)

    assert cli.main(["update", "--version", "v0.3.0", "--home", str(fake_home)]) == 1
    cap = capsys.readouterr()
    assert len(uv_calls) == 1
    err_lines = [line.strip() for line in cap.err.splitlines() if line.strip()]
    expected_line_1 = "uv tool install --force git+https://github.com/vdtongdev/paddock.git@v0.3.0"
    expected_line_2 = "paddock install --update"
    assert expected_line_1 in err_lines
    assert expected_line_2 in err_lines
    assert err_lines.index(expected_line_2) == err_lines.index(expected_line_1) + 1
    assert (agy_plugin / "plugin.json").read_text(encoding="utf-8") == sentinel_manifest

    # Also verify --json locked payload
    assert cli.main(["update", "--version", "v0.3.0", "--home", str(fake_home), "--json"]) == 1
    locked_json = json.loads(capsys.readouterr().out)
    assert locked_json["status"] == "locked"
    assert locked_json["exit_code"] == 1
    assert locked_json["recovery_commands"] == [expected_line_1, expected_line_2]


def test_update_windows_uv_tool_self_invocation_skips_uv_and_leaves_plugins_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Simulates Windows `uv tool` self-invocation with PowerShell absent (`pwsh`/`powershell` -> None),
    # exercising the `locked` fallback without spawning uv or a background helper.
    tool_venv = tmp_path / "uv" / "tools" / "paddock"
    (tool_venv / "Scripts").mkdir(parents=True)
    (tool_venv / "uv-receipt.toml").write_text(
        "[tool]\n"
        'requirements = [{ name = "paddock", git = "https://github.com/vdtongdev/paddock.git?rev=v0.1.0" }]\n'
        'entrypoints = [{ name = "paddock", install-path = "C:/Users/example/.local/bin/paddock.exe", from = "paddock" }]\n',
        encoding="utf-8",
    )

    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)
    agy_plugin = fake_home / ".gemini" / "config" / "plugins" / "paddock"
    agy_plugin.mkdir(parents=True)
    sentinel_manifest = '{"name":"paddock","version":"0.1.0","sentinel":true}\n'
    (agy_plugin / "plugin.json").write_text(sentinel_manifest, encoding="utf-8")

    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater.sys, "prefix", str(tool_venv))
    monkeypatch.setattr(updater.sys, "executable", str(tool_venv / "Scripts" / "python.exe"))
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: "C:\\uv\\uv.exe" if name == "uv" else None,
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError(
                "subprocess.run must not execute uv tool install --force during Windows self-update"
            )
        ),
    )

    assert cli.main(["update", "--version", "v0.3.1", "--home", str(fake_home)]) == 1
    cap = capsys.readouterr()
    err_lines = [line.strip() for line in cap.err.splitlines() if line.strip()]
    expected_line_1 = "uv tool install --force git+https://github.com/vdtongdev/paddock.git@v0.3.1"
    expected_line_2 = "paddock install --update"
    assert expected_line_1 in err_lines
    assert expected_line_2 in err_lines
    assert err_lines.index(expected_line_2) == err_lines.index(expected_line_1) + 1
    assert (agy_plugin / "plugin.json").read_text(encoding="utf-8") == sentinel_manifest

    assert cli.main(["update", "--version", "v0.3.1", "--home", str(fake_home), "--json"]) == 1
    locked_json = json.loads(capsys.readouterr().out)
    assert locked_json["status"] == "locked"
    assert locked_json["exit_code"] == 1
    assert locked_json["recovery_commands"] == [expected_line_1, expected_line_2]
    assert (agy_plugin / "plugin.json").read_text(encoding="utf-8") == sentinel_manifest

    # --dry-run and --plugins-only still succeed under the same Windows uv tool prefix
    assert (
        cli.main(["update", "--version", "v0.3.1", "--dry-run", "--home", str(fake_home), "--json"])
        == 0
    )
    dry_json = json.loads(capsys.readouterr().out)
    assert dry_json["status"] == "dry-run"
    assert (agy_plugin / "plugin.json").read_text(encoding="utf-8") == sentinel_manifest

    assert cli.main(["update", "--plugins-only", "--home", str(fake_home), "--json"]) == 0
    plugins_json = json.loads(capsys.readouterr().out)
    assert plugins_json["mode"] == "plugins-only"
    assert plugins_json["status"] == "updated"


def test_is_windows_uv_tool_self_invocation_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    paddock_venv = tmp_path / "uv" / "tools" / "Paddock"
    (paddock_venv / "Scripts").mkdir(parents=True)
    receipt = paddock_venv / "uv-receipt.toml"
    receipt.write_text(
        "[tool]\n"
        'requirements = [{ name = "paddock" }]\n',
        encoding="utf-8",
    )

    # Non-Windows never triggers pre-flight self-invocation guard
    monkeypatch.setattr(updater.sys, "platform", "linux")
    monkeypatch.setattr(updater.sys, "prefix", str(paddock_venv))
    monkeypatch.setattr(updater.sys, "executable", str(paddock_venv / "Scripts" / "python.exe"))
    assert updater._is_windows_uv_tool_self_invocation() is False

    # Windows detects distinct sys.executable parent.parent when sys.prefix is base Python
    base_prefix = tmp_path / "base_python"
    base_prefix.mkdir()
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater.sys, "prefix", str(base_prefix))
    assert updater._is_windows_uv_tool_self_invocation() is True

    # Malformed uv-receipt.toml falls back to prefix.name.lower() == "paddock"
    receipt.write_text("[tool\nbad toml", encoding="utf-8")
    assert updater._is_windows_uv_tool_self_invocation() is True

    other_venv = tmp_path / "uv" / "tools" / "other"
    (other_venv / "Scripts").mkdir(parents=True)
    (other_venv / "uv-receipt.toml").write_text("[tool\nbad toml", encoding="utf-8")
    monkeypatch.setattr(updater.sys, "prefix", str(other_venv))
    monkeypatch.setattr(updater.sys, "executable", str(other_venv / "Scripts" / "python.exe"))
    assert updater._is_windows_uv_tool_self_invocation() is False

    # Unrelated receipt mentioning paddock only as a dependency is not self-invocation
    (other_venv / "uv-receipt.toml").write_text(
        "[tool]\n"
        'requirements = [{ name = "other" }, { name = "paddock" }]\n'
        'entrypoints = [{ name = "other", from = "other" }]\n',
        encoding="utf-8",
    )
    assert updater._is_windows_uv_tool_self_invocation() is False

    # Missing uv still reports missing-uv error rather than locked, and --check still succeeds
    monkeypatch.setattr(updater.sys, "prefix", str(paddock_venv))
    monkeypatch.setattr(updater.sys, "executable", str(paddock_venv / "Scripts" / "python.exe"))
    receipt.write_text(
        "[tool]\n"
        'entrypoints = [{ name = "paddock", from = "paddock" }]\n',
        encoding="utf-8",
    )
    assert cli.main(["update", "--check", "--version", "v0.3.1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "check"

    monkeypatch.setattr(updater.shutil, "which", lambda _name: None)
    assert cli.main(["update", "--version", "v0.3.1", "--json"]) == 1
    missing_uv = json.loads(capsys.readouterr().out)
    assert missing_uv["status"] == "error"
    assert "not found on PATH" in missing_uv["error"]


class _FakePopenProc:
    def __init__(self, pid: int = 12345) -> None:
        self.pid = pid


def _setup_windows_uv_tool_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tool_venv = tmp_path / "uv" / "tools" / "paddock"
    (tool_venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (tool_venv / "uv-receipt.toml").write_text(
        "[tool]\n"
        'requirements = [{ name = "paddock", git = "https://github.com/vdtongdev/paddock.git?rev=v0.1.0" }]\n'
        'entrypoints = [{ name = "paddock", install-path = "C:/Users/example/.local/bin/paddock.exe", from = "paddock" }]\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater.sys, "prefix", str(tool_venv))
    monkeypatch.setattr(updater.sys, "executable", str(tool_venv / "Scripts" / "python.exe"))
    return tool_venv


def _seed_antigravity_sentinel(
    home_dir: Path,
    manifest_text: str = '{"name":"paddock","version":"0.0.1","sentinel":true}\n',
) -> Path:
    (home_dir / ".gemini").mkdir(parents=True, exist_ok=True)
    agy_plugin = home_dir / ".gemini" / "config" / "plugins" / "paddock"
    agy_plugin.mkdir(parents=True, exist_ok=True)
    plugin_json = agy_plugin / "plugin.json"
    plugin_json.write_text(manifest_text, encoding="utf-8")
    return plugin_json


def test_update_up_to_date_fast_path_and_error_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_tag = f"v{paddock.__version__}"
    sentinel_manifest = '{"name":"paddock","version":"0.0.1","sentinel":true}\n'
    fake_home = tmp_path / "home"
    sentinel_path = _seed_antigravity_sentinel(fake_home, sentinel_manifest)

    which_calls: list[str] = []
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: (which_calls.append(name), None)[1],
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.Popen must not run")),
    )
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda req, timeout=15.0: _FakeHTTPResponse({"tag_name": current_tag}),
    )

    # --json mode via GitHub Release tag matching __version__
    assert cli.main(["update", "--home", str(fake_home), "--json"]) == 0
    up_json = json.loads(capsys.readouterr().out)
    assert up_json["action"] == "update"
    assert up_json["mode"] == "full"
    assert up_json["status"] == "up-to-date"
    assert up_json["ok"] is True
    assert up_json["cli_skipped"] is True
    assert up_json["exit_code"] == 0
    assert up_json["current_version"] == paddock.__version__
    assert up_json["target_ref"] == current_tag
    assert up_json["target_tag"] == current_tag
    assert up_json["ref_source"] == "github-api"
    assert up_json["messages"][0] == f"Paddock CLI is already up to date (v{paddock.__version__}); synced plugins."
    assert up_json["plugin_install"]["action"] == "install"
    assert "uv" not in which_calls
    assert sentinel_path.read_text(encoding="utf-8") != sentinel_manifest

    # Text mode also short-circuits before Windows detached helper under uv tool self-invocation
    text_home = tmp_path / "text_home"
    text_sentinel = _seed_antigravity_sentinel(text_home, sentinel_manifest)
    _setup_windows_uv_tool_env(tmp_path, monkeypatch)
    which_calls.clear()

    assert cli.main(["update", "--version", current_tag, "--home", str(text_home)]) == 0
    cap_text = capsys.readouterr()
    assert cap_text.err == ""
    out_lines = cap_text.out.splitlines()
    assert out_lines[0] == f"Paddock CLI is already up to date (v{paddock.__version__}); synced plugins."
    assert any("Installed Antigravity plugin" in line for line in out_lines)
    assert "uv" not in which_calls
    assert "pwsh" not in which_calls
    assert "powershell" not in which_calls
    assert text_sentinel.read_text(encoding="utf-8") != sentinel_manifest

    # Plugin sync failure on the fast path returns error payload with redacted secrets
    secret_a = "ghp_fastSyncSecretToken999"
    secret_b = "github_pat_fastSyncSecret888"
    monkeypatch.setenv("GITHUB_TOKEN", secret_a)
    monkeypatch.setenv("GH_TOKEN", secret_b)
    monkeypatch.setattr(
        installer,
        "install_targets",
        lambda **kwargs: (_ for _ in ()).throw(
            RuntimeError(f"sync failed: Authorization: Bearer {secret_a} {secret_b}")
        ),
    )

    assert cli.main(["update", "--version", current_tag, "--home", str(fake_home), "--json"]) == 1
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["action"] == "update"
    assert err_json["mode"] == "full"
    assert err_json["status"] == "error"
    assert err_json["ok"] is False
    assert err_json["exit_code"] == 1
    assert err_json["target_ref"] == current_tag
    assert secret_a not in err_json["error"]
    assert secret_b not in err_json["error"]
    assert "[REDACTED]" in err_json["error"]

    assert cli.main(["update", "--version", current_tag, "--home", str(fake_home)]) == 1
    cap_err = capsys.readouterr()
    assert cap_err.out == ""
    assert cap_err.err.startswith("error: ")
    assert secret_a not in cap_err.err
    assert secret_b not in cap_err.err
    assert "[REDACTED]" in cap_err.err


def test_update_force_bypasses_fast_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_tag = f"v{paddock.__version__}"
    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)

    # Non-self-invocation: --force runs synchronous uv + upgraded paddock install
    monkeypatch.setattr(updater.sys, "platform", "linux")
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: f"/mock/bin/{name}" if name in ("uv", "paddock") else None,
    )
    run_calls: list[list[str]] = []

    def _run_force(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append(list(args))
        if Path(args[0]).name == "paddock":
            return _completed(
                args,
                returncode=0,
                stdout=json.dumps({"action": "install", "platforms": ["antigravity"]}),
            )
        return _completed(args, returncode=0)

    monkeypatch.setattr(updater.subprocess, "run", _run_force)
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Popen must not run")),
    )

    assert cli.main(["update", "--version", current_tag, "--force", "--home", str(fake_home), "--json"]) == 0
    force_json = json.loads(capsys.readouterr().out)
    assert force_json["status"] == "updated"
    assert force_json["target_ref"] == current_tag
    assert run_calls == [
        [
            "/mock/bin/uv",
            "tool",
            "install",
            "--force",
            f"git+https://github.com/vdtongdev/paddock.git@{current_tag}",
        ],
        [
            "/mock/bin/paddock",
            "install",
            "--update",
            "--home",
            str(fake_home.resolve()),
            "--json",
        ],
    ]

    # Windows uv tool self-invocation: --force bypasses fast path and spawns detached helper
    _setup_windows_uv_tool_env(tmp_path, monkeypatch)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    monkeypatch.setattr(updater.tempfile, "tempdir", str(staging_dir))
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: {"uv": "C:\\uv\\uv.exe", "pwsh": "C:\\pwsh\\pwsh.exe"}.get(name),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda args, **kwargs: (popen_calls.append((list(args), dict(kwargs))), _FakePopenProc(51515))[1],
    )

    assert cli.main(["update", "--version", current_tag, "--force", "--home", str(fake_home), "--json"]) == 0
    sched_json = json.loads(capsys.readouterr().out)
    assert sched_json["status"] == "scheduled"
    assert sched_json["ok"] is True
    assert sched_json["exit_code"] == 0
    assert sched_json["detached"] is True
    assert sched_json["helper_pid"] == 51515
    assert sched_json["target_ref"] == current_tag
    assert len(popen_calls) == 1
    job_path = Path(popen_calls[0][0][-1])
    job_data = json.loads(job_path.read_text(encoding="utf-8"))
    assert job_data["tool_spec"] == f"git+https://github.com/vdtongdev/paddock.git@{current_tag}"


def test_update_dry_run_up_to_date_and_force(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_tag = f"v{paddock.__version__}"
    sentinel_manifest = '{"name":"paddock","version":"0.0.1","sentinel":true}\n'
    fake_home = tmp_path / "home"
    sentinel_path = _seed_antigravity_sentinel(fake_home, sentinel_manifest)

    _setup_windows_uv_tool_env(tmp_path, monkeypatch)
    which_calls: list[str] = []
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: (which_calls.append(name), None)[1],
    )
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.Popen must not run")),
    )

    assert cli.main(["update", "--version", current_tag, "--dry-run", "--home", str(fake_home), "--json"]) == 0
    dry_json = json.loads(capsys.readouterr().out)
    assert dry_json["mode"] == "dry-run"
    assert dry_json["status"] == "dry-run"
    assert dry_json["ok"] is True
    assert dry_json["exit_code"] == 0
    assert dry_json["messages"][0] == f"[dry-run] Paddock CLI is already up to date (v{paddock.__version__}); skipping uv reinstall"
    assert not any("uv tool install --force" in m for m in dry_json["messages"])
    assert any("[dry-run] copy" in m for m in dry_json["messages"])
    assert "uv" not in which_calls
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    # Text mode
    assert cli.main(["update", "--version", current_tag, "--dry-run", "--home", str(fake_home)]) == 0
    cap_text = capsys.readouterr()
    assert cap_text.err == ""
    assert f"[dry-run] Paddock CLI is already up to date (v{paddock.__version__}); skipping uv reinstall" in cap_text.out
    assert "uv tool install --force" not in cap_text.out
    assert "[dry-run] copy" in cap_text.out
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    # --dry-run --force keeps uv reinstall preview
    assert (
        cli.main(["update", "--version", current_tag, "--dry-run", "--force", "--home", str(fake_home), "--json"])
        == 0
    )
    dry_force_json = json.loads(capsys.readouterr().out)
    assert dry_force_json["messages"][0] == (
        f"[dry-run] run: uv tool install --force git+https://github.com/vdtongdev/paddock.git@{current_tag}"
    )
    assert not any("skipping uv reinstall" in m for m in dry_force_json["messages"])
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest


def test_update_windows_detached_self_update_and_home_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (major, minor, _patch), _ = version.parse_semver(paddock.__version__)
    newer_tag = f"v{major}.{minor + 1}.0"
    sentinel_manifest = '{"name":"paddock","version":"0.0.1","sentinel":true}\n'
    fake_home = tmp_path / "home"
    sentinel_path = _seed_antigravity_sentinel(fake_home, sentinel_manifest)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    monkeypatch.setattr(updater.tempfile, "tempdir", str(staging_dir))
    _setup_windows_uv_tool_env(tmp_path, monkeypatch)

    secret_a = "ghp_detachedSecretToken111"
    secret_b = "github_pat_detachedSecretToken222"
    monkeypatch.setenv("GITHUB_TOKEN", secret_a)
    monkeypatch.setenv("GH_TOKEN", secret_b)

    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda args, **kwargs: (popen_calls.append((list(args), dict(kwargs))), _FakePopenProc(42424))[1],
    )

    # 1. Newer tag from GitHub API: `pwsh` preferred over `powershell`, defaults to `home_dir/.paddock/logs`
    pwsh_path = r"C:\Program Files\PowerShell\7\pwsh.exe"
    powershell_path = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    uv_path = r"C:\uv\uv.exe"
    paddock_bin_path = r"C:\Users\example\.local\bin\paddock.exe"
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda req, timeout=15.0: _FakeHTTPResponse({"tag_name": newer_tag}),
    )
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: {
            "uv": uv_path,
            "pwsh": pwsh_path,
            "powershell": powershell_path,
            "paddock": paddock_bin_path,
        }.get(name),
    )

    assert cli.main(["update", "--platform", "antigravity", "--home", str(fake_home), "--json"]) == 0
    sched = json.loads(capsys.readouterr().out)

    assert len(popen_calls) == 1
    cmd_1, kwargs_1 = popen_calls[-1]
    script_path_1 = Path(cmd_1[cmd_1.index("-File") + 1])
    job_path_1 = Path(cmd_1[cmd_1.index("-JobFile") + 1])
    assert script_path_1.name == "run_update.ps1"
    assert job_path_1.name == "job.json"
    assert script_path_1.parent == job_path_1.parent
    assert script_path_1.parent.name.startswith("paddock-update-")
    assert cmd_1 == [
        pwsh_path,
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path_1),
        "-JobFile",
        str(job_path_1),
    ]
    assert kwargs_1["stdin"] is subprocess.DEVNULL
    assert kwargs_1["stdout"] is subprocess.DEVNULL
    assert kwargs_1["stderr"] is subprocess.DEVNULL
    assert kwargs_1["close_fds"] is True
    assert kwargs_1["creationflags"] == (0x00000200 | 0x08000000)

    job_raw_1 = job_path_1.read_text(encoding="utf-8")
    ps1_raw_1 = script_path_1.read_text(encoding="utf-8")
    for secret in (secret_a, secret_b):
        assert secret not in job_raw_1
        assert secret not in ps1_raw_1

    assert "invoke-expression" not in ps1_raw_1.lower()
    assert "ConvertFrom-Json" in ps1_raw_1
    assert "& $job.uv_bin" in ps1_raw_1
    assert "& $paddockBin" in ps1_raw_1
    assert "finally" in ps1_raw_1
    assert "Remove-Item" in ps1_raw_1

    job_1 = json.loads(job_raw_1)
    expected_home_paddock = fake_home.resolve() / ".paddock"
    log_path_1 = Path(job_1["log_path"])
    assert job_1["parent_pid"] == os.getpid()
    assert job_1["uv_bin"] == uv_path
    assert job_1["tool_spec"] == f"git+https://github.com/vdtongdev/paddock.git@{newer_tag}"
    assert job_1["paddock_bin"] == paddock_bin_path
    assert job_1["install_args"] == [
        "install",
        "--update",
        "--platform",
        "antigravity",
        "--home",
        str(fake_home.resolve()),
    ]
    assert job_1["paddock_home"] == ""
    assert log_path_1.parent == expected_home_paddock / "logs"
    assert (expected_home_paddock / "logs").is_dir()
    assert re.fullmatch(r"update-\d{8}-\d{6}-\d+\.log", log_path_1.name)

    assert sched == {
        "action": "update",
        "mode": "full",
        "status": "scheduled",
        "ok": True,
        "exit_code": 0,
        "detached": True,
        "helper_pid": 42424,
        "log_path": job_1["log_path"],
        "current_version": paddock.__version__,
        "target_ref": newer_tag,
        "target_tag": newer_tag,
        "ref_source": "github-api",
        "messages": [
            f"Started background Paddock update (v{paddock.__version__} -> {newer_tag}).",
            f"Log: {job_1['log_path']}",
        ],
    }
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    # 2. `powershell` fallback when `pwsh` absent + `--main` + text stdout + `PADDOCK_HOME` over `home_dir/.paddock`
    env_paddock_home = tmp_path / "env_paddock_home"
    monkeypatch.setenv("PADDOCK_HOME", str(env_paddock_home))
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: {"uv": uv_path, "powershell": powershell_path}.get(name),
    )

    assert cli.main(["update", "--main", "--home", str(fake_home)]) == 0
    cap_main = capsys.readouterr()
    assert cap_main.err == ""
    assert len(popen_calls) == 2
    cmd_2, _ = popen_calls[-1]
    assert cmd_2[0] == powershell_path
    job_2 = json.loads(Path(cmd_2[cmd_2.index("-JobFile") + 1]).read_text(encoding="utf-8"))
    assert job_2["tool_spec"] == "git+https://github.com/vdtongdev/paddock.git@main"
    assert job_2["paddock_bin"] == ""
    assert job_2["install_args"] == ["install", "--update", "--home", str(fake_home.resolve())]
    assert job_2["paddock_home"] == ""
    assert Path(job_2["log_path"]).parent == env_paddock_home.resolve() / "logs"
    assert cap_main.out.splitlines() == [
        f"Started background Paddock update (v{paddock.__version__} -> main).",
        f"Log: {job_2['log_path']}",
    ]

    # 3. Explicit `paddock_home` wins over `PADDOCK_HOME` and `home_dir/.paddock` (with `--force` + `repo`)
    explicit_paddock_home = tmp_path / "explicit_paddock_home"
    current_tag = f"v{paddock.__version__}"
    assert (
        updater.run_update(
            version=current_tag,
            force=True,
            platform="claude",
            home_dir=fake_home,
            paddock_home=explicit_paddock_home,
            repo=REPO_ROOT,
            json_output=True,
        )
        == 0
    )
    sched_3 = json.loads(capsys.readouterr().out)
    assert sched_3["status"] == "scheduled"
    assert len(popen_calls) == 3
    cmd_3, _ = popen_calls[-1]
    job_3 = json.loads(Path(cmd_3[cmd_3.index("-JobFile") + 1]).read_text(encoding="utf-8"))
    assert Path(job_3["log_path"]).parent == explicit_paddock_home.resolve() / "logs"
    assert job_3["paddock_home"] == str(explicit_paddock_home.resolve())
    assert job_3["tool_spec"] == f"git+https://github.com/vdtongdev/paddock.git@{current_tag}"
    assert job_3["install_args"] == [
        "install",
        "--update",
        "--platform",
        "claude",
        "--home",
        str(fake_home.resolve()),
        "--repo",
        str(REPO_ROOT),
    ]
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest


def test_update_windows_detached_fallback_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (major, minor, _patch), _ = version.parse_semver(paddock.__version__)
    newer_tag = f"v{major}.{minor + 1}.0"
    sentinel_manifest = '{"name":"paddock","version":"0.0.1","sentinel":true}\n'
    fake_home = tmp_path / "home"
    sentinel_path = _seed_antigravity_sentinel(fake_home, sentinel_manifest)

    _setup_windows_uv_tool_env(tmp_path, monkeypatch)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir()
    monkeypatch.setattr(updater.tempfile, "tempdir", str(staging_dir))

    created_tmp_dirs: list[Path] = []
    real_mkdtemp = updater.tempfile.mkdtemp

    def _tracking_mkdtemp(*args: Any, **kwargs: Any) -> str:
        created = real_mkdtemp(*args, **kwargs)
        created_tmp_dirs.append(Path(created))
        return created

    monkeypatch.setattr(updater.tempfile, "mkdtemp", _tracking_mkdtemp)
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )

    # 1. Missing PowerShell falls back to `locked` with no leftover temp dirs and plugins untouched
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: r"C:\uv\uv.exe" if name == "uv" else None,
    )
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("Popen must not run without PowerShell")),
    )

    assert cli.main(["update", "--version", newer_tag, "--home", str(fake_home), "--json"]) == 1
    locked_no_ps = json.loads(capsys.readouterr().out)
    assert locked_no_ps["status"] == "locked"
    assert locked_no_ps["ok"] is False
    assert locked_no_ps["exit_code"] == 1
    assert locked_no_ps["recovery_commands"] == [
        f"uv tool install --force git+https://github.com/vdtongdev/paddock.git@{newer_tag}",
        "paddock install --update",
    ]
    assert list(staging_dir.iterdir()) == []
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    # 2. `subprocess.Popen` raising OSError removes `paddock-update-*` temp dir and falls back to `locked`
    monkeypatch.setattr(
        updater.shutil,
        "which",
        lambda name: {"uv": r"C:\uv\uv.exe", "pwsh": r"C:\pwsh\pwsh.exe"}.get(name),
    )

    def _fail_popen(*args: Any, **kwargs: Any) -> Any:
        raise OSError("spawn blocked")

    monkeypatch.setattr(updater.subprocess, "Popen", _fail_popen)

    assert cli.main(["update", "--version", newer_tag, "--home", str(fake_home), "--json"]) == 1
    locked_ose = json.loads(capsys.readouterr().out)
    assert len(created_tmp_dirs) == 1
    assert created_tmp_dirs[0].name.startswith("paddock-update-")
    assert not created_tmp_dirs[0].exists()
    assert list(staging_dir.iterdir()) == []
    assert locked_ose["status"] == "locked"
    assert locked_ose["ok"] is False
    assert locked_ose["exit_code"] == 1
    assert locked_ose["recovery_commands"][-1] == "paddock install --update"
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    assert cli.main(["update", "--version", newer_tag, "--home", str(fake_home)]) == 1
    cap_err = capsys.readouterr()
    assert len(created_tmp_dirs) == 2
    assert not created_tmp_dirs[1].exists()
    assert list(staging_dir.iterdir()) == []
    err_lines = [line.strip() for line in cap_err.err.splitlines() if line.strip()]
    assert err_lines[-1] == "paddock install --update"
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest


def test_update_check_and_plugins_only_invariance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (major, minor, _patch), _ = version.parse_semver(paddock.__version__)
    current_tag = f"v{paddock.__version__}"
    newer_tag = f"v{major}.{minor + 1}.0"
    sentinel_manifest = '{"name":"paddock","version":"0.0.1","sentinel":true}\n'
    fake_home = tmp_path / "home"
    sentinel_path = _seed_antigravity_sentinel(fake_home, sentinel_manifest)

    _setup_windows_uv_tool_env(tmp_path, monkeypatch)

    def _guard_which(name: str) -> str | None:
        if name in ("uv", "pwsh", "powershell"):
            raise AssertionError(f"{name} must not be looked up")
        return None

    monkeypatch.setattr(updater.shutil, "which", _guard_which)
    monkeypatch.setattr(
        updater.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.run must not run")),
    )
    monkeypatch.setattr(
        updater.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("subprocess.Popen must not run")),
    )

    # --check matching __version__ in --json and text modes
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda req, timeout=15.0: _FakeHTTPResponse({"tag_name": current_tag}),
    )
    assert cli.main(["update", "--check", "--json"]) == 0
    check_json = json.loads(capsys.readouterr().out)
    assert check_json == {
        "action": "update",
        "mode": "check",
        "status": "up-to-date",
        "ok": True,
        "exit_code": 0,
        "current_version": paddock.__version__,
        "target_ref": current_tag,
        "target_tag": current_tag,
        "ref_source": "github-api",
        "update_available": False,
    }

    assert cli.main(["update", "--check"]) == 0
    cap_check = capsys.readouterr()
    assert cap_check.err == ""
    assert cap_check.out.strip() == f"Paddock is up to date (v{paddock.__version__}; latest: {current_tag})."

    # --check with newer tag in text mode without hitting network
    monkeypatch.setattr(
        updater.urllib.request,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("urlopen must not run")),
    )
    assert cli.main(["update", "--check", "--version", newer_tag]) == 0
    assert capsys.readouterr().out.strip() == f"Update available: {paddock.__version__} -> {newer_tag} (source: version)"

    # --plugins-only --dry-run preserves payload/text and leaves installed plugins untouched
    assert cli.main(["update", "--plugins-only", "--dry-run", "--home", str(fake_home), "--json"]) == 0
    po_dry_json = json.loads(capsys.readouterr().out)
    assert po_dry_json["action"] == "update"
    assert po_dry_json["mode"] == "dry-run"
    assert po_dry_json["status"] == "dry-run"
    assert po_dry_json["ok"] is True
    assert po_dry_json["exit_code"] == 0
    assert po_dry_json["dry_run"] is True
    assert po_dry_json["plugins_only"] is True
    assert po_dry_json["target_ref"] == current_tag
    assert po_dry_json["ref_source"] == "local"
    assert not any("uv tool install" in m for m in po_dry_json["messages"])
    assert not any("skipping uv reinstall" in m for m in po_dry_json["messages"])
    assert any("[dry-run] copy" in m for m in po_dry_json["messages"])
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    assert cli.main(["update", "--plugins-only", "--dry-run", "--home", str(fake_home)]) == 0
    cap_po_dry = capsys.readouterr()
    assert cap_po_dry.err == ""
    assert "[dry-run] copy" in cap_po_dry.out
    assert "uv tool install" not in cap_po_dry.out
    assert "skipping uv reinstall" not in cap_po_dry.out
    assert sentinel_path.read_text(encoding="utf-8") == sentinel_manifest

    # --plugins-only in --json and text modes
    assert cli.main(["update", "--plugins-only", "--home", str(fake_home), "--json"]) == 0
    po_json = json.loads(capsys.readouterr().out)
    assert po_json["action"] == "update"
    assert po_json["mode"] == "plugins-only"
    assert po_json["status"] == "updated"
    assert po_json["ok"] is True
    assert po_json["exit_code"] == 0
    assert po_json["plugins_only"] is True
    assert po_json["target_ref"] == current_tag
    assert po_json["target_tag"] == current_tag
    assert po_json["plugin_install"]["action"] == "install"
    assert sentinel_path.read_text(encoding="utf-8") != sentinel_manifest

    assert cli.main(["update", "--plugins-only", "--home", str(fake_home)]) == 0
    cap_po = capsys.readouterr()
    assert cap_po.err == ""
    assert "Installed Antigravity plugin" in cap_po.out


def test_backward_compatible_script_wrappers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for attr in ("install_antigravity", "install_claude", "main", "shutil", "_copy_plugin_tree"):
        assert hasattr(install_script, attr)

    fake_home = tmp_path / "home"
    (fake_home / ".gemini").mkdir(parents=True)
    monkeypatch.setattr(installer.shutil, "which", lambda _name: None)

    assert install_script.main(["--platform", "antigravity", "--home", str(fake_home), "--dry-run"]) == 0
    assert "[dry-run]" in capsys.readouterr().out
    assert not (fake_home / ".gemini" / "config" / "plugins" / "paddock").exists()

    assert install_script.main(["--platform", "antigravity", "--home", str(fake_home)]) == 0
    assert "Installed Antigravity plugin" in capsys.readouterr().out
    assert (fake_home / ".gemini" / "config" / "plugins" / "paddock" / "plugin.json").is_file()

    assert install_script.main(["--platform", "antigravity", "--home", str(fake_home), "--uninstall"]) == 0
    assert "Removed" in capsys.readouterr().out
    assert not (fake_home / ".gemini" / "config" / "plugins" / "paddock").exists()

    # models.py wrapper matches `paddock models show --json`
    paddock_home = tmp_path / "paddock_home"
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))
    assert models_script.main(["show", "--json"]) == 0
    wrapper_models = json.loads(capsys.readouterr().out)
    assert cli.main(["models", "show", "--json"]) == 0
    cli_models = json.loads(capsys.readouterr().out)
    assert wrapper_models == cli_models

    # End-to-end subprocess checks in isolated environment
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["PADDOCK_HOME"] = str(paddock_home)

    install_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "install.py"), "--platform", "all", "--dry-run"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert "[dry-run]" in install_proc.stdout

    models_proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "models.py"), "show", "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    assert json.loads(models_proc.stdout)["effective_preset"] == "balanced"


def _git_in(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )


def _init_git_repo(path: Path, *, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git_in(path, "init", "-b", branch)
    _git_in(path, "config", "user.name", "Test User")
    _git_in(path, "config", "user.email", "test@example.com")
    (path / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git_in(path, "add", "README.md")
    _git_in(path, "commit", "-m", "initial commit")
    return path


def test_worktree_cli_help_create_and_list(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["worktree", "--help"]) == 0
    wt_help = capsys.readouterr().out
    for subcmd in ("create", "list", "remove"):
        assert subcmd in wt_help

    help_proc = subprocess.run(
        [sys.executable, "-m", "paddock.cli", "worktree", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        shell=False,
    )
    for subcmd in ("create", "list", "remove"):
        assert subcmd in help_proc.stdout

    repo = _init_git_repo(tmp_path / "repo")
    _git_in(repo, "branch", "base-dev")
    (repo / "README.md").write_text("# Updated Main\n", encoding="utf-8")
    _git_in(repo, "add", "README.md")
    _git_in(repo, "commit", "-m", "second commit on main")

    # Source .codegraph dir lets --no-codegraph distinguish skipped_disabled vs skipped_no_source_index
    (repo / ".codegraph").mkdir()

    plan_file = repo / "docs" / "plans" / "feature-one.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text("# Plan\n\nApproved.\n", encoding="utf-8")

    notes_dir = repo / "notes"
    notes_dir.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (notes_dir / name).write_text(f"note {name}\n", encoding="utf-8")

    # Create with --prefix, --base, --plan-path, multi-arg + repeated --copy, --no-codegraph, --json
    assert (
        cli.main(
            [
                "worktree",
                "create",
                "feature-one",
                "--prefix",
                "fix",
                "--base",
                "base-dev",
                "--plan-path",
                "docs/plans/feature-one.md",
                "--copy",
                "notes/a.txt",
                "notes/b.txt",
                "--copy",
                "notes/c.txt",
                "--no-codegraph",
                "--cwd",
                str(repo),
                "--json",
            ]
        )
        == 0
    )
    created_json = json.loads(capsys.readouterr().out)
    wt_one = (repo / ".worktrees" / "feature-one").resolve()
    assert Path(created_json["repo_root"]) == repo.resolve()
    assert Path(created_json["worktree_path"]) == wt_one
    assert created_json["branch"] == "fix/feature-one"
    assert created_json["base"] == "base-dev"
    assert created_json["created"] is True
    assert created_json["reused"] is False
    assert created_json["exclude_updated"] is True
    assert created_json["codegraph_status"] == "skipped_disabled"
    assert set(created_json["copied_files"]) == {
        "docs/plans/feature-one.md",
        "notes/a.txt",
        "notes/b.txt",
        "notes/c.txt",
    }
    assert _git_in(wt_one, "rev-parse", "HEAD").stdout.strip() == _git_in(repo, "rev-parse", "base-dev").stdout.strip()
    assert (wt_one / "docs" / "plans" / "feature-one.md").read_text(encoding="utf-8") == "# Plan\n\nApproved.\n"
    for name in ("a.txt", "b.txt", "c.txt"):
        assert (wt_one / "notes" / name).read_text(encoding="utf-8") == f"note {name}\n"

    # Idempotent reuse in human-readable text mode
    assert (
        cli.main(
            [
                "worktree",
                "create",
                "feature-one",
                "--prefix",
                "fix",
                "--no-codegraph",
                "--cwd",
                str(repo),
            ]
        )
        == 0
    )
    reuse_text = capsys.readouterr().out
    assert "Reused worktree:" in reuse_text
    assert "fix/feature-one" in reuse_text
    assert "CodeGraph: skipped_disabled" in reuse_text

    # Second worktree with default prefix & base in human-readable text mode
    assert (
        cli.main(
            [
                "worktree",
                "create",
                "text-wt",
                "--no-codegraph",
                "--cwd",
                str(repo),
            ]
        )
        == 0
    )
    create_text = capsys.readouterr().out
    assert "Created worktree:" in create_text
    assert "branch: feat/text-wt" in create_text
    assert "base: main" in create_text
    assert "CodeGraph: skipped_disabled" in create_text

    # List --json and text output
    assert cli.main(["worktree", "list", "--cwd", str(repo), "--json"]) == 0
    list_json = json.loads(capsys.readouterr().out)
    assert Path(list_json["repo_root"]) == repo.resolve()
    by_slug = {entry["slug"]: entry for entry in list_json["worktrees"]}
    assert set(by_slug) == {None, "feature-one", "text-wt"}
    assert by_slug[None]["is_main"] is True
    assert by_slug["feature-one"]["is_paddock_managed"] is True
    assert by_slug["feature-one"]["branch"] == "fix/feature-one"
    assert by_slug["text-wt"]["branch"] == "feat/text-wt"

    assert cli.main(["worktree", "list", "--cwd", str(repo)]) == 0
    list_text = capsys.readouterr().out
    assert "Repository:" in list_text
    assert "[main]" in list_text
    assert "fix/feature-one" in list_text
    assert "[paddock:feature-one]" in list_text
    assert "feat/text-wt" in list_text
    assert "[paddock:text-wt]" in list_text


def test_worktree_cli_remove_and_error_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    # 1. Remove without --delete-branch keeps branch (text output)
    assert cli.main(["worktree", "create", "keep-branch", "--no-codegraph", "--cwd", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["worktree", "remove", "keep-branch", "--cwd", str(repo)]) == 0
    rm_keep_out = capsys.readouterr().out
    assert "Removed worktree:" in rm_keep_out
    assert "keep-branch" in rm_keep_out
    assert "Deleted branch:" not in rm_keep_out
    assert _git_in(repo, "show-ref", "--verify", "--quiet", "refs/heads/feat/keep-branch", check=False).returncode == 0

    # 2. Clean --delete-branch succeeds (--json and text)
    assert cli.main(["worktree", "create", "merged-json", "--no-codegraph", "--cwd", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["worktree", "remove", "merged-json", "--delete-branch", "--cwd", str(repo), "--json"]) == 0
    rm_merged_json = json.loads(capsys.readouterr().out)
    assert rm_merged_json["removed"] is True
    assert rm_merged_json["branch"] == "feat/merged-json"
    assert rm_merged_json["branch_deleted"] is True
    assert rm_merged_json["branch_delete_warning"] is None
    assert _git_in(repo, "show-ref", "--verify", "--quiet", "refs/heads/feat/merged-json", check=False).returncode != 0

    assert cli.main(["worktree", "create", "merged-text", "--no-codegraph", "--cwd", str(repo)]) == 0
    capsys.readouterr()
    assert cli.main(["worktree", "remove", "merged-text", "--delete-branch", "--cwd", str(repo)]) == 0
    rm_merged_text = capsys.readouterr().out
    assert "Removed worktree:" in rm_merged_text
    assert "Deleted branch: feat/merged-text" in rm_merged_text
    assert "Warning:" not in rm_merged_text

    # 3. Unmerged --delete-branch removes worktree cleanly and emits branch_delete_warning
    for slug, use_json in (("unmerged-json", True), ("unmerged-text", False)):
        assert cli.main(["worktree", "create", slug, "--no-codegraph", "--cwd", str(repo)]) == 0
        capsys.readouterr()
        wt_path = repo / ".worktrees" / slug
        (wt_path / "feature.txt").write_text("unmerged work\n", encoding="utf-8")
        _git_in(wt_path, "add", "feature.txt")
        _git_in(wt_path, "commit", "-m", f"unmerged commit on {slug}")

        args = ["worktree", "remove", slug, "--delete-branch", "--cwd", str(repo)]
        if use_json:
            args.append("--json")
        assert cli.main(args) == 0
        out = capsys.readouterr().out
        if use_json:
            payload = json.loads(out)
            assert payload["removed"] is True
            assert payload["branch_deleted"] is False
            assert payload["branch_delete_warning"]
        else:
            assert "Removed worktree:" in out
            assert "Warning:" in out
            assert "not fully merged" in out
        assert not wt_path.exists()
        assert _git_in(repo, "show-ref", "--verify", "--quiet", f"refs/heads/feat/{slug}", check=False).returncode == 0

    # 4. Dirty worktree removal is refused (exit 1 in both text and --json modes)
    assert cli.main(["worktree", "create", "dirty-wt", "--no-codegraph", "--cwd", str(repo)]) == 0
    capsys.readouterr()
    dirty_wt = repo / ".worktrees" / "dirty-wt"
    (dirty_wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    assert cli.main(["worktree", "remove", "dirty-wt", "--cwd", str(repo)]) == 1
    assert "error:" in capsys.readouterr().err
    assert dirty_wt.is_dir()

    assert cli.main(["worktree", "remove", "dirty-wt", "--cwd", str(repo), "--json"]) == 1
    dirty_err_json = json.loads(capsys.readouterr().err)
    assert "error" in dirty_err_json
    assert dirty_wt.is_dir()

    # 5. Invalid slug, invalid prefix, and non-git directory errors exit 1
    assert cli.main(["worktree", "create", "../escape", "--cwd", str(repo)]) == 1
    assert "error:" in capsys.readouterr().err

    assert cli.main(["worktree", "create", "BadSlug", "--cwd", str(repo), "--json"]) == 1
    bad_slug_json = json.loads(capsys.readouterr().err)
    assert "Invalid worktree slug" in bad_slug_json["error"]

    assert cli.main(["worktree", "remove", "bad/slug", "--cwd", str(repo)]) == 1
    assert "error:" in capsys.readouterr().err

    assert cli.main(["worktree", "create", "valid-slug", "--prefix", "bogus", "--cwd", str(repo)]) == 1
    assert "Invalid branch prefix" in capsys.readouterr().err

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    assert cli.main(["worktree", "list", "--cwd", str(non_git)]) == 1
    assert "Not a git repository" in capsys.readouterr().err
