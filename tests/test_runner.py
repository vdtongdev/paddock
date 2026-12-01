"""Unit and integration tests for core/config/runner.py and synced paddock_core/runner.py."""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

from core.config import models, runner

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNNER_CLIS: tuple[Path, ...] = (
    REPO_ROOT / "core" / "config" / "runner.py",
    REPO_ROOT / "platforms" / "antigravity" / "scripts" / "paddock_core" / "runner.py",
    REPO_ROOT / "platforms" / "claude" / "scripts" / "paddock_core" / "runner.py",
)


@pytest.fixture(autouse=True)
def _clear_runner_probe_cache() -> None:
    runner._PROBE_CACHE.clear()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)


def _create_mock_dsh(
    bin_dir: Path,
    *,
    name: str = "dsh",
    py_body: str | None = None,
) -> Path:
    """Create a cross-platform mock `dsh` executable (`.cmd` on Windows, executable script on POSIX)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    py_path = bin_dir / f"{name}_impl.py"
    if py_body is None:
        py_body = """
import os
import pathlib
import sys

args = sys.argv[1:]
if "--help" in args:
    if os.environ.get("MOCK_DSH_PATCH_ONLY_HELP"):
        print("usage: dsh\\n  --profile <name>\\n  --patch <file>")
    else:
        print("usage: dsh\\n  --profile <name>\\n  --patch <file>\\n  --model <model>\\n  --effort <effort>")
    sys.exit(0)

prompt = ""
if args and args[-1] == "-":
    # Reconfigure preserves universal-newline translation for Windows subprocess.run(text=True) pipes.
    sys.stdin.reconfigure(encoding="utf-8")
    prompt = sys.stdin.read()
elif args:
    prompt = args[-1]

capture_file = os.environ.get("MOCK_DSH_CAPTURE_PROMPT")
if capture_file:
    pathlib.Path(capture_file).write_text(prompt, encoding="utf-8")

capture_argv = os.environ.get("MOCK_DSH_CAPTURE_ARGV")
if capture_argv:
    pathlib.Path(capture_argv).write_text("\\n".join(args), encoding="utf-8")

if os.environ.get("MOCK_DSH_TOUCH_README"):
    readme = pathlib.Path("README.md")
    readme.write_text(readme.read_text(encoding="utf-8") + "edited-by-runner\\n", encoding="utf-8")

create_rel = os.environ.get("MOCK_DSH_CREATE_FILE")
if create_rel:
    target = pathlib.Path(create_rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("created by runner\\n", encoding="utf-8")

for env_var in os.environ.get("MOCK_DSH_ECHO_ENVS", "").split(","):
    env_var = env_var.strip()
    if env_var and env_var in os.environ:
        print(f"echo stdout {env_var}={os.environ[env_var]}")
        print(f"echo stderr {env_var}={os.environ[env_var]}", file=sys.stderr)

extra_stdout = os.environ.get("MOCK_DSH_STDOUT")
if extra_stdout:
    print(extra_stdout)
extra_stderr = os.environ.get("MOCK_DSH_STDERR")
if extra_stderr:
    print(extra_stderr, file=sys.stderr)

print("OK")
sys.exit(int(os.environ.get("MOCK_DSH_EXIT_CODE", "0")))
"""
    py_path.write_text(py_body.lstrip("\n"), encoding="utf-8")
    if os.name == "nt":
        shim = bin_dir / f"{name}.cmd"
        shim.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\n',
            encoding="utf-8",
        )
        return shim
    shim = bin_dir / name
    shim.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{py_path}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


def _patch_symlink_paths(monkeypatch: pytest.MonkeyPatch, targets: set[Path]) -> None:
    orig_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self in targets:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)


def _runner_cfg(binary: str | Path, **overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "adapter": "dsh",
        "binary": str(binary),
        "profile": "headless",
        "api_key_env": "SVISOR_API_KEY",
        "extra_env_passthrough": [],
        "timeout_seconds": 60,
        "on_error": "block",
        "allow_git_mode": False,
    }
    cfg.update(overrides)
    return cfg


def test_dsh_adapter_argv_which_shims_and_large_prompt_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bin_dir = tmp_path / "shims"
    real_shim = _create_mock_dsh(bin_dir, name="dsh")
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paddock_home = tmp_path / "paddock"

    # 1. Resolve bare `dsh` via PATH (resolving `.cmd` shim on Windows or executable on POSIX)
    env_with_path = {"PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", "")}
    if os.name == "nt":
        env_with_path["PATHEXT"] = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    resolved = runner._resolve_binary_executable("dsh", env_with_path)
    assert resolved is not None
    assert Path(resolved).resolve() == real_shim.resolve()

    # 2. Explicitly verify shutil.which Windows .cmd and .exe shim resolution
    for shim_name in ("dsh.cmd", "dsh.exe"):
        fake_shim = tmp_path / "winshims" / shim_name
        fake_shim.parent.mkdir(parents=True, exist_ok=True)
        fake_shim.write_text("stub", encoding="utf-8")
        monkeypatch.setattr(shutil, "which", lambda _b, path=None, s=fake_shim: str(s))
        assert runner._resolve_binary_executable("dsh", {"PATH": str(fake_shim.parent)}) == str(fake_shim)
    monkeypatch.undo()

    # 3. DshAdapter builds `--profile headless` argv and inserts `--` for leading-hyphen prompts
    adapter = runner.DshAdapter()
    inv_short = adapter.build_invocation(
        binary=str(real_shim),
        profile="headless",
        model="allard-flash",
        effort="medium",
        prompt="Fix bug in foo.py",
        cwd=repo,
        env=env_with_path,
        resolved_binary=str(real_shim),
    )
    assert inv_short.argv[:3] == [str(real_shim), "--profile", "headless"]
    assert "--model" in inv_short.argv and "allard-flash" in inv_short.argv
    assert "--effort" in inv_short.argv and "medium" in inv_short.argv
    assert inv_short.argv[-1] == "Fix bug in foo.py"
    assert inv_short.prompt_transport == "argv"
    assert inv_short.stdin_text == ""
    assert inv_short.cleanup_paths == []

    inv_dash = adapter.build_invocation(
        binary=str(real_shim),
        profile="headless",
        model=None,
        effort=None,
        prompt="-starts-with-dash",
        cwd=repo,
        env=env_with_path,
        resolved_binary=str(real_shim),
    )
    assert inv_dash.argv[-2:] == ["--", "-starts-with-dash"]

    # 3b. When --model/--effort are not advertised in --help, cordis.patch.yml builds temp --patch overlay
    dsh_home = tmp_path / "dsh_home"
    patch_cfg = dsh_home / "profiles" / "headless" / "cordis.patch.yml"
    patch_cfg.parent.mkdir(parents=True, exist_ok=True)
    patch_cfg.write_text(
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      svisor:\n"
        "        models:\n"
        "          - id: allard-flash\n"
        "            reasoningEfforts:\n"
        "              high: {}\n",
        encoding="utf-8",
    )
    runner._PROBE_CACHE.clear()
    inv_patch = adapter.build_invocation(
        binary=str(real_shim),
        profile="headless",
        model="allard-flash",
        effort="high",
        prompt="Run with patch",
        cwd=repo,
        env={**env_with_path, "DSH_HOME": str(dsh_home), "MOCK_DSH_PATCH_ONLY_HELP": "1"},
        resolved_binary=str(real_shim),
    )
    assert "--patch" in inv_patch.argv
    assert "--model" not in inv_patch.argv
    assert len(inv_patch.cleanup_paths) == 1
    patch_file = inv_patch.cleanup_paths[0]
    assert patch_file.is_file()
    assert "allard-flash" in patch_file.read_text(encoding="utf-8")
    runner._cleanup_paths(inv_patch.cleanup_paths)
    assert not patch_file.exists()
    runner._PROBE_CACHE.clear()

    # 4. >32KB UTF-8 prompt falls back to stdin + temp UTF-8 prompt file, cleaned up after execution
    large_prompt = "Implement café 日本語 task:\n" + ("A" * 34_000)
    assert len(large_prompt) > 32_768

    inv_large = adapter.build_invocation(
        binary=str(real_shim),
        profile="headless",
        model=None,
        effort=None,
        prompt=large_prompt,
        cwd=repo,
        env=env_with_path,
        resolved_binary=str(real_shim),
    )
    assert inv_large.prompt_transport == "stdin"
    assert inv_large.argv == [str(real_shim), "--profile", "headless", "-"]
    assert inv_large.stdin_text == large_prompt
    assert inv_large.prompt_file is not None
    assert inv_large.prompt_file.is_file()
    assert inv_large.prompt_file.read_text(encoding="utf-8") == large_prompt
    assert inv_large.prompt_file in inv_large.cleanup_paths
    runner._cleanup_paths(inv_large.cleanup_paths)
    assert not inv_large.prompt_file.exists()

    # 5. Full execute_task verifies shell=False, stdin delivery >32KB, and temp file cleanup on success & failure
    observed_cleanup_paths: list[Path] = []
    observed_shell_flags: list[Any] = []
    orig_build = runner.DshAdapter.build_invocation
    orig_sub_run = subprocess.run

    def spy_build(self, **kwargs):
        inv = orig_build(self, **kwargs)
        observed_cleanup_paths.extend(inv.cleanup_paths)
        return inv

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and Path(cmd[0]).name.startswith("dsh"):
            observed_shell_flags.append(kwargs.get("shell"))
            # While subprocess.run is invoked, temp prompt file exists before finally cleanup
            for p in observed_cleanup_paths:
                assert p.exists()
        return orig_sub_run(cmd, *args, **kwargs)

    monkeypatch.setattr(runner.DshAdapter, "build_invocation", spy_build)
    monkeypatch.setattr(subprocess, "run", spy_run)

    captured_prompt_file = tmp_path / "captured_prompt.txt"
    run_env = {
        **os.environ,
        **env_with_path,
        "SVISOR_API_KEY": "secret-token-1234",
        "MOCK_DSH_CAPTURE_PROMPT": str(captured_prompt_file),
    }
    res_ok = runner.execute_task(
        platform="claude",
        role="implementer",
        cwd=repo,
        prompt=large_prompt,
        runner_name="svisor-dsh",
        runner_config=_runner_cfg("dsh"),
        home=paddock_home,
        env=run_env,
    )
    assert res_ok["status"] == "DONE"
    assert observed_shell_flags == [False]
    assert captured_prompt_file.read_text(encoding="utf-8") == large_prompt
    assert observed_cleanup_paths and all(not p.exists() for p in observed_cleanup_paths)

    # Verify cleanup also happens when subprocess exits non-zero
    observed_cleanup_paths.clear()
    res_fail = runner.execute_task(
        platform="claude",
        role="implementer",
        cwd=repo,
        prompt=large_prompt,
        runner_name="svisor-dsh",
        runner_config=_runner_cfg("dsh"),
        home=paddock_home,
        env={**run_env, "MOCK_DSH_EXIT_CODE": "2"},
    )
    assert res_fail["status"] == "BLOCKED: env"
    assert observed_cleanup_paths and all(not p.exists() for p in observed_cleanup_paths)


def test_dsh_cordis_patch_utf8_bom_applies_effort_override(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh_home"
    patch_cfg = dsh_home / "profiles" / "headless" / "cordis.patch.yml"
    patch_cfg.parent.mkdir(parents=True, exist_ok=True)
    patch_cfg.write_text(
        "- id: llm-pi-ai\n"
        "  config:\n"
        "    providers:\n"
        "      svisor:\n"
        "        models:\n"
        "          - id: allard-flash\n"
        "            reasoningEfforts:\n"
        "              off: {}\n"
        "              low: {}\n"
        "              medium: {}\n"
        "              high: {}\n"
        "- id: agent-default-model\n"
        "  config:\n"
        "    provider: svisor\n"
        "    model: allard-flash\n"
        "    reasoningEffort: high\n",
        encoding="utf-8-sig",
    )
    assert patch_cfg.read_bytes().startswith(b"\xef\xbb\xbf")

    hints = runner._load_dsh_profile_hints("headless", {"DSH_HOME": str(dsh_home)})
    assert hints["providers"] == {"svisor": {"allard-flash": {"off", "low", "medium", "high"}}}
    assert hints["default_effort"] == "high"

    overlay_path, note = runner._build_cordis_patch_overlay(
        hints=hints,
        model="allard-flash",
        effort="medium",
    )
    try:
        assert note is None
        assert overlay_path is not None
        assert 'reasoningEffort: "medium"' in overlay_path.read_text(encoding="utf-8")
    finally:
        if overlay_path is not None:
            runner._cleanup_paths([overlay_path])


def test_preflight_blocks_missing_binary_and_env_vars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paddock_home = tmp_path / "paddock"
    mock_bin = _create_mock_dsh(tmp_path / "bin")

    spawned: list[Any] = []
    orig_run = subprocess.run

    def guard_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] != "git":
            spawned.append(cmd)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guard_run)

    # Missing binary
    res_no_bin = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg("nonexistent-dsh-binary-xyz"),
        home=paddock_home,
        env={"PATH": str(tmp_path / "empty"), "SVISOR_API_KEY": "valid-key"},
    )
    assert res_no_bin["status"] == "BLOCKED: env"
    assert "not found" in res_no_bin["summary"]
    assert spawned == []

    # Missing api_key_env
    res_missing_key = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg(mock_bin),
        home=paddock_home,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert res_missing_key["status"] == "BLOCKED: env"
    assert "SVISOR_API_KEY" in res_missing_key["summary"]
    assert spawned == []

    # Empty / whitespace api_key_env
    res_empty_key = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg(mock_bin),
        home=paddock_home,
        env={"PATH": os.environ.get("PATH", ""), "SVISOR_API_KEY": "   "},
    )
    assert res_empty_key["status"] == "BLOCKED: env"
    assert "SVISOR_API_KEY" in res_empty_key["summary"]
    assert spawned == []

    # Missing or empty extra_env_passthrough
    cfg_extra = _runner_cfg(mock_bin, extra_env_passthrough=["SVISOR_BASE_URL", "EXTRA_TOKEN"])
    res_missing_extra = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg_extra,
        home=paddock_home,
        env={
            "PATH": os.environ.get("PATH", ""),
            "SVISOR_API_KEY": "valid-key",
            "SVISOR_BASE_URL": "https://example.invalid",
            "EXTRA_TOKEN": "  ",
        },
    )
    assert res_missing_extra["status"] == "BLOCKED: env"
    assert "EXTRA_TOKEN" in res_missing_extra["summary"]
    assert spawned == []

    # test_runner fails closed identically on missing env
    smoke_fail = runner.test_runner(
        "svisor-dsh",
        runner_config=cfg_extra,
        cwd=repo,
        home=paddock_home,
        env={"PATH": os.environ.get("PATH", ""), "SVISOR_API_KEY": "valid-key"},
    )
    assert smoke_fail["ok"] is False
    assert smoke_fail["status"] == "BLOCKED: env"
    assert "SVISOR_BASE_URL" in smoke_fail["error"]
    assert spawned == []


def test_cwd_and_plan_path_security_bare_roots_and_symlinks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paddock_home = tmp_path / "paddock"
    mock_bin = _create_mock_dsh(tmp_path / "bin")
    cfg = _runner_cfg(mock_bin)
    env = {"PATH": os.environ.get("PATH", ""), "SVISOR_API_KEY": "valid-key"}

    # Bare drive / filesystem roots rejected fail-closed
    for root_cwd in ("C:\\", "C:/", "D:\\", "/"):
        res = runner.execute_task(
            cwd=root_cwd,
            prompt="Task",
            runner_name="svisor-dsh",
            runner_config=cfg,
            home=paddock_home,
            env=env,
        )
        assert res["status"] == "BLOCKED: env"
        assert "bare drive" in res["summary"]

        smoke = runner.test_runner("svisor-dsh", runner_config=cfg, cwd=root_cwd, home=paddock_home, env=env)
        assert smoke["ok"] is False
        assert smoke["status"] == "BLOCKED: env"

    # Symlink escape checks on cwd, parent dir, .git, plan_path, prompt_file, and runner log dir
    _patch_symlink_paths(monkeypatch, {repo})
    res_sym_cwd = runner.execute_task(
        cwd=repo, prompt="Task", runner_name="svisor-dsh", runner_config=cfg, home=paddock_home, env=env
    )
    assert res_sym_cwd["status"] == "BLOCKED: env"
    assert "symlink" in res_sym_cwd["summary"]
    monkeypatch.undo()

    _patch_symlink_paths(monkeypatch, {repo / ".git"})
    res_sym_git = runner.execute_task(
        cwd=repo, prompt="Task", runner_name="svisor-dsh", runner_config=cfg, home=paddock_home, env=env
    )
    assert res_sym_git["status"] == "BLOCKED: env"
    assert "symlink" in res_sym_git["summary"]
    monkeypatch.undo()

    # Windows junction detection check
    orig_is_junction = getattr(Path, "is_junction", None)
    monkeypatch.setattr(Path, "is_junction", lambda self: self == repo, raising=False)
    res_junc = runner.execute_task(
        cwd=repo, prompt="Task", runner_name="svisor-dsh", runner_config=cfg, home=paddock_home, env=env
    )
    assert res_junc["status"] == "BLOCKED: env"
    assert "junction" in res_junc["summary"]
    if orig_is_junction is None:
        monkeypatch.delattr(Path, "is_junction", raising=False)
    else:
        monkeypatch.undo()

    # Plan path containment & headers
    outside_plan = tmp_path / "outside-plan.md"
    outside_plan.write_text("- **Agent:** `implementer`\n- **Files:** `a.py`\n", encoding="utf-8")
    res_escape_plan = runner.execute_task(
        cwd=repo,
        prompt="Task",
        plan_path=outside_plan,
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env,
    )
    assert res_escape_plan["status"] == "BLOCKED: env"
    assert "escapes" in res_escape_plan["summary"]

    plan_inside = repo / "docs" / "plans" / "feat.md"
    plan_inside.parent.mkdir(parents=True, exist_ok=True)
    plan_inside.write_text("Missing required headers\n", encoding="utf-8")
    res_bad_plan = runner.execute_task(
        cwd=repo,
        prompt="Task",
        plan_path=plan_inside,
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env,
    )
    assert res_bad_plan["status"] == "BLOCKED: env"
    assert "Agent:" in res_bad_plan["summary"]

    plan_inside.write_text("- **Agent:** `implementer`\n- **Files:** `README.md`\n", encoding="utf-8")
    _patch_symlink_paths(monkeypatch, {plan_inside})
    res_sym_plan = runner.execute_task(
        cwd=repo,
        prompt="Task",
        plan_path=plan_inside,
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env,
    )
    assert res_sym_plan["status"] == "BLOCKED: env"
    assert "symlink" in res_sym_plan["summary"]
    monkeypatch.undo()

    # Symlinked prompt_file and symlinked logs/runners directory
    sym_prompt = tmp_path / "prompt.txt"
    sym_prompt.write_text("hello", encoding="utf-8")
    _patch_symlink_paths(monkeypatch, {sym_prompt})
    res_sym_pf = runner.execute_task(
        cwd=repo,
        prompt_file=sym_prompt,
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env,
    )
    assert res_sym_pf["status"] == "BLOCKED: env"
    monkeypatch.undo()

    _patch_symlink_paths(monkeypatch, {paddock_home / "logs" / "runners"})
    res_sym_log = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env,
    )
    assert res_sym_log["status"] == "BLOCKED: env"
    assert "log" in res_sym_log["summary"].lower()


def test_onedrive_and_cloud_reparse_detection_and_blocking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mock_bin = _create_mock_dsh(tmp_path / "bin")
    paddock_home = tmp_path / "paddock"
    cfg = _runner_cfg(mock_bin)
    base_env = {"PATH": os.environ.get("PATH", ""), "SVISOR_API_KEY": "valid-key"}

    # 1. OneDrive path segment emits stderr warning + payload warnings
    od_repo = tmp_path / "OneDrive - ExampleOrg" / "repo"
    _init_git_repo(od_repo)
    res_od = runner.execute_task(
        cwd=od_repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=base_env,
    )
    err_out = capsys.readouterr().err
    assert "paddock runner warning:" in err_out
    assert "OneDrive" in err_out
    assert res_od["status"] == "DONE"
    assert res_od["warnings"] and "OneDrive" in res_od["warnings"][0]

    # 2. OneDrive env var prefix match also emits warning
    plain_repo = tmp_path / "cloud-synced" / "repo"
    _init_git_repo(plain_repo)
    env_od_var = {**base_env, "OneDriveCommercial": str(tmp_path / "cloud-synced")}
    res_od_env = runner.execute_task(
        cwd=plain_repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=env_od_var,
    )
    assert "OneDrive" in capsys.readouterr().err
    assert res_od_env["warnings"]

    # 3. Cloud reparse-point lstat attributes fail closed with BLOCKED: env without invoking binary
    orig_lstat = os.lstat
    real_st = orig_lstat(plain_repo)

    def fake_cloud_lstat(path, *args, **kwargs):
        if Path(path) == plain_repo:
            return SimpleNamespace(
                st_mode=real_st.st_mode,
                st_ino=real_st.st_ino,
                st_dev=real_st.st_dev,
                st_nlink=real_st.st_nlink,
                st_uid=real_st.st_uid,
                st_gid=real_st.st_gid,
                st_size=real_st.st_size,
                st_atime=real_st.st_atime,
                st_mtime=real_st.st_mtime,
                st_ctime=real_st.st_ctime,
                st_mtime_ns=real_st.st_mtime_ns,
                st_file_attributes=runner._FILE_ATTRIBUTE_REPARSE_POINT | runner._FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS,
                st_reparse_tag=runner._IO_REPARSE_TAG_ONEDRIVE,
            )
        return orig_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_cloud_lstat)
    res_reparse = runner.execute_task(
        cwd=plain_repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=base_env,
    )
    assert res_reparse["status"] == "BLOCKED: env"
    assert "reparse" in res_reparse["summary"].lower()
    assert res_reparse["warnings"]
    monkeypatch.undo()

    # 4. os.path.realpath EPERM error fails closed with BLOCKED: env
    orig_realpath = os.path.realpath

    def fake_realpath(path, *, strict=False):
        if strict and Path(path) == plain_repo:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return orig_realpath(path, strict=strict)

    monkeypatch.setattr(os.path, "realpath", fake_realpath)
    res_eperm = runner.execute_task(
        cwd=plain_repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=cfg,
        home=paddock_home,
        env=base_env,
    )
    assert res_eperm["status"] == "BLOCKED: env"
    assert "realpath" in res_eperm["summary"].lower()
    assert res_eperm["warnings"]


def test_fallback_native_and_mode_git_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paddock_home = tmp_path / "paddock"
    mock_bin = _create_mock_dsh(tmp_path / "bin")

    spawned: list[Any] = []
    orig_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and cmd[0] != "git":
            spawned.append(cmd)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)

    # on_error="fallback_native" returns FALLBACK_NATIVE on missing binary or missing api_key_env
    fb_missing_bin = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg("missing-dsh-bin", on_error="fallback_native"),
        home=paddock_home,
        env={"PATH": str(tmp_path / "empty"), "SVISOR_API_KEY": "valid-key"},
    )
    assert fb_missing_bin["status"] == "FALLBACK_NATIVE"
    assert fb_missing_bin["handoff"] == "native"
    assert fb_missing_bin["reason"] == "preflight_failed"
    assert fb_missing_bin["changed_files"] == []
    assert spawned == []

    fb_missing_env = runner.execute_task(
        cwd=repo,
        prompt="Task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg(mock_bin, on_error="fallback_native"),
        home=paddock_home,
        env={"PATH": os.environ.get("PATH", "")},
    )
    assert fb_missing_env["status"] == "FALLBACK_NATIVE"
    assert fb_missing_env["handoff"] == "native"
    assert fb_missing_env["reason"] == "preflight_failed"
    assert spawned == []

    # Mode: git blocked when allow_git_mode=False
    for mode_arg in ("git", "Mode: git"):
        git_fb = runner.execute_task(
            cwd=repo,
            prompt="Commit changes",
            mode=mode_arg,
            runner_name="svisor-dsh",
            runner_config=_runner_cfg(mock_bin, allow_git_mode=False),
            home=paddock_home,
            env={"PATH": os.environ.get("PATH", ""), "SVISOR_API_KEY": "valid-key"},
        )
        assert git_fb["status"] == "FALLBACK_NATIVE"
        assert git_fb["handoff"] == "native"
        assert git_fb["reason"] == "mode_git_isolated"
        assert git_fb["changed_files"] == []
    assert spawned == []

    # Mode: git executes when allow_git_mode=True
    git_ok = runner.execute_task(
        cwd=repo,
        prompt="Commit changes",
        mode="Mode: git",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg(mock_bin, allow_git_mode=True),
        home=paddock_home,
        env={
            **os.environ,
            "SVISOR_API_KEY": "valid-key",
            "MOCK_DSH_TOUCH_README": "1",
        },
    )
    assert git_ok["status"] == "DONE"
    assert git_ok["changed_files"] == ["README.md"]
    assert len(spawned) >= 1


def test_timeout_captures_partial_edits_and_writes_redacted_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    paddock_home = tmp_path / "paddock"
    mock_bin = _create_mock_dsh(tmp_path / "bin")

    secret_api = "svisor-timeout-secret-1111"
    secret_extra = "aux-timeout-secret-2222"
    seen_timeouts: list[Any] = []
    orig_run = subprocess.run

    def timeout_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd and Path(cmd[0]).name.startswith("dsh"):
            if "--help" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="usage: dsh", stderr="")
            seen_timeouts.append((kwargs.get("timeout"), kwargs.get("shell")))
            # Leave partial edits on disk before timing out
            (repo / "README.md").write_text("partial-readme\n", encoding="utf-8")
            (repo / "partial_edit.py").write_text("x = 1\n", encoding="utf-8")
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=30,
                output=f"partial stdout {secret_api}\n".encode("utf-8"),
                stderr=f"partial stderr {secret_extra}\nBearer tok_leak_9999\n".encode("utf-8"),
            )
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", timeout_run)

    res = runner.execute_task(
        platform="claude",
        role="implementer",
        cwd=repo,
        prompt="Long task",
        runner_name="svisor-dsh",
        runner_config=_runner_cfg(
            mock_bin,
            timeout_seconds=30,
            api_key_env="SVISOR_API_KEY",
            extra_env_passthrough=["AUX_SECRET"],
        ),
        home=paddock_home,
        env={
            **os.environ,
            "SVISOR_API_KEY": secret_api,
            "AUX_SECRET": secret_extra,
        },
    )

    assert seen_timeouts == [(30, False)]
    assert res["status"] == "BLOCKED: env"
    assert "timed out" in res["summary"]
    assert res["changed_files"] == ["README.md", "partial_edit.py"]

    log_path = Path(res["log_path"])
    assert log_path.is_file()
    assert log_path.parent == (paddock_home / "logs" / "runners").resolve()
    log_text = log_path.read_text(encoding="utf-8")
    assert "timed_out: True" in log_text
    assert "[REDACTED]" in log_text

    serialized = json.dumps(res)
    for secret in (secret_api, secret_extra, "tok_leak_9999"):
        assert secret not in log_text
        assert secret not in serialized
        assert all(secret not in item for item in res["evidence"])


def test_end_to_end_execution_secret_redaction_and_changed_files_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paddock_home = tmp_path / "paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "untouched_tracked.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "untouched_tracked.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "add tracked"], check=True, capture_output=True)

    # Pre-existing dirty & untracked files untouched by runner must not be reported in changed_files
    (repo / "untouched_tracked.txt").write_text("v1-preexisting-dirty\n", encoding="utf-8")
    (repo / "preexisting_untracked.txt").write_text("keep-out\n", encoding="utf-8")

    plan = repo / "docs" / "plans" / "task.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("- **Agent:** `implementer`\n- **Files:** `README.md`, `src/new_module.py`\n", encoding="utf-8")

    mock_bin = _create_mock_dsh(tmp_path / "bin")
    models.runner_add(
        "svisor-dsh",
        adapter="dsh",
        binary=str(mock_bin),
        profile="headless",
        api_key_env="SVISOR_API_KEY",
        extra_env_passthrough=["AUX_RUNNER_TOKEN"],
        scope="global",
        cwd=repo,
    )
    models.set_override(
        "claude",
        "implementer",
        runner="svisor-dsh",
        model="org/allard-flash",
        effort="medium",
        scope="project",
        cwd=repo,
    )

    secret_api = "svisor-super-secret-value-12345"
    secret_aux = "aux-runner-secret-value-67890"
    bearer_tok = "bearer-leaked-secret-8888"
    sk_tok = "sk-proj-leakedtoken99999"
    assign_tok = "raw-assign-secret-777"

    run_env = {
        **os.environ,
        "SVISOR_API_KEY": secret_api,
        "AUX_RUNNER_TOKEN": secret_aux,
        "MOCK_DSH_TOUCH_README": "1",
        "MOCK_DSH_CREATE_FILE": "src/new_module.py",
        "MOCK_DSH_ECHO_ENVS": "SVISOR_API_KEY,AUX_RUNNER_TOKEN",
        "MOCK_DSH_STDOUT": f"Authorization: Bearer {bearer_tok}\ntoken={sk_tok}",
        "MOCK_DSH_STDERR": f"api_key={assign_tok}",
    }
    res = runner.execute_task(
        platform="claude",
        role="implementer",
        cwd=repo,
        prompt="Implement new module",
        plan_path=plan,
        mode="quick",
        env=run_env,
    )

    assert {"status", "summary", "evidence", "unverified", "changed_files"} <= set(res)
    assert res["status"] == "DONE"
    assert res["exit_code"] == 0
    assert res["runner"] == "svisor-dsh"
    assert res["changed_files"] == ["README.md", "src/new_module.py"]
    assert res["unverified"] == ["Awaiting native verifier"]
    assert any(item.startswith("git_diff_stat:\n") for item in res["evidence"])

    log_path = Path(res["log_path"])
    assert log_path.is_file()
    assert log_path.parent == (paddock_home / "logs" / "runners").resolve()
    assert re.fullmatch(r"\d{8}T\d{12}Z-implementer\.log", log_path.name)
    raw_log = log_path.read_bytes()
    assert b"\r\n" not in raw_log
    log_text = raw_log.decode("utf-8")
    assert "[REDACTED]" in log_text

    serialized = json.dumps(res)
    for leaked in (secret_api, secret_aux, bearer_tok, sk_tok, assign_tok):
        assert leaked not in log_text
        assert leaked not in serialized
        assert leaked not in res["summary"]
        assert all(leaked not in item for item in res["evidence"])

    # Non-zero exit captures partial edits made during failed execution
    res_partial = runner.execute_task(
        platform="claude",
        role="implementer",
        cwd=repo,
        prompt="Failing edit",
        mode="quick",
        env={
            **os.environ,
            "SVISOR_API_KEY": secret_api,
            "AUX_RUNNER_TOKEN": secret_aux,
            "MOCK_DSH_CREATE_FILE": "src/partial_fail.py",
            "MOCK_DSH_ECHO_ENVS": "SVISOR_API_KEY",
            "MOCK_DSH_EXIT_CODE": "2",
        },
    )
    assert res_partial["status"] == "BLOCKED: env"
    assert res_partial["exit_code"] == 2
    assert res_partial["changed_files"] == ["src/partial_fail.py"]
    partial_log = Path(res_partial["log_path"])
    assert partial_log.is_file()
    assert secret_api not in partial_log.read_text(encoding="utf-8")
    assert secret_api not in json.dumps(res_partial)


@pytest.mark.parametrize("runner_cli", RUNNER_CLIS, ids=lambda p: p.relative_to(REPO_ROOT).as_posix())
def test_runner_cli_entrypoint_parity(tmp_path: Path, runner_cli: Path) -> None:
    paddock_home = tmp_path / "paddock"
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mock_bin = _create_mock_dsh(tmp_path / "bin")

    models.runner_add(
        "svisor-dsh",
        adapter="dsh",
        binary=str(mock_bin),
        api_key_env="SVISOR_API_KEY",
        scope="global",
        cwd=repo,
        home=paddock_home,
    )
    models.set_override(
        "claude",
        "implementer",
        runner="svisor-dsh",
        model="allard-flash",
        effort="medium",
        scope="project",
        cwd=repo,
        home=paddock_home,
    )

    help_proc = subprocess.run(
        [sys.executable, str(runner_cli), "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert help_proc.returncode == 0
    assert "--platform" in help_proc.stdout
    assert "--json" in help_proc.stdout

    # Successful CLI execution -> exit 0, WORKER_SCHEMA JSON
    env_ok = os.environ.copy()
    env_ok["PADDOCK_HOME"] = str(paddock_home)
    env_ok["SVISOR_API_KEY"] = "cli-secret-999"
    env_ok["MOCK_DSH_CREATE_FILE"] = "cli_out.txt"
    proc_ok = subprocess.run(
        [
            sys.executable,
            str(runner_cli),
            "--platform",
            "claude",
            "--role",
            "implementer",
            "--cwd",
            str(repo),
            "--prompt",
            "Create cli_out.txt",
            "--mode",
            "quick",
            "--json",
        ],
        env=env_ok,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    payload_ok = json.loads(proc_ok.stdout)
    assert payload_ok["status"] == "DONE"
    assert payload_ok["changed_files"] == ["cli_out.txt"]

    # Mode: git fallback -> exit 0, FALLBACK_NATIVE
    proc_git = subprocess.run(
        [
            sys.executable,
            str(runner_cli),
            "--platform",
            "claude",
            "--role",
            "implementer",
            "--cwd",
            str(repo),
            "--prompt",
            "Commit work",
            "--mode",
            "git",
            "--json",
        ],
        env=env_ok,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_git.returncode == 0, proc_git.stderr
    assert json.loads(proc_git.stdout)["status"] == "FALLBACK_NATIVE"

    # Missing API key env -> exit 1, BLOCKED: env
    env_missing = os.environ.copy()
    env_missing["PADDOCK_HOME"] = str(paddock_home)
    env_missing.pop("SVISOR_API_KEY", None)
    proc_fail = subprocess.run(
        [
            sys.executable,
            str(runner_cli),
            "--platform",
            "claude",
            "--role",
            "implementer",
            "--cwd",
            str(repo),
            "--prompt",
            "Should fail",
            "--mode",
            "quick",
            "--json",
        ],
        env=env_missing,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert proc_fail.returncode == 1
    assert json.loads(proc_fail.stdout)["status"] == "BLOCKED: env"
