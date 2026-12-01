# Implementation Plan: Windows Self-Update & Up-to-Date Fast Path for `paddock update`

Date: 2026-12-01
Spec: [docs/specs/windows-self-update.md](../specs/windows-self-update.md)
Target Branch: `feat/windows-self-update` (worktree `.worktrees/windows-self-update` off `main`)

---

## Execution Rules & Hard Constraints

- **Worktree isolation before source edits:** Main checkout is currently on `main`. After Gate 2 approval, create or reuse `.worktrees/windows-self-update` on branch `feat/windows-self-update` via `paddock_paddock-worktree` (`worktree_create`, passing `plan_path="docs/plans/windows-self-update.md"`) and run `build_plan.py` with `Args.worktree` pointing to that worktree so `branch-guard` never blocks source/test/doc edits.
- **Zero third-party runtime dependencies:** All code in `paddock/` must use Python 3.12+ standard library only (`pyproject.toml` `dependencies = []`).
- **Scope & non-goal boundaries:**
  - Preserve synchronous in-process `uv` upgrade behavior on macOS/Linux (and non-`uv-tool` Windows invocations) when a CLI upgrade is required.
  - Do **not** auto-clean `uv` caches, bump release versions (`pyproject.toml`, `paddock/__init__.py`), or edit `CHANGELOG.md`.
- **Cross-platform CI compatibility:** `.github/workflows/ci.yml` runs `pytest` on both `ubuntu-latest` and `windows-latest`. Access `subprocess.CREATE_NEW_PROCESS_GROUP` and `subprocess.CREATE_NO_WINDOW` via `getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)` and `getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)` so tests monkeypatching `sys.platform = "win32"` pass on Linux as well as Windows.
- **Security invariants:** Never pass `shell=True`, never use `Invoke-Expression` or interpolated shell strings in PowerShell, serialize dynamic job parameters solely via `json.dumps()` / `ConvertFrom-Json` and `& $bin @args`, validate git refs through existing `version_mod.validate_release_tag()` / literal `"main"`, never write `GITHUB_TOKEN` or `GH_TOKEN` to `job.json` or `run_update.ps1`, and clean up temporary directories in both `Popen` failure paths and PowerShell `finally`.

---

### Task 1 — Add `--force` CLI Flag, Up-to-Date Fast Path & `--update` Recovery Command

- **Agent:** `paddock-implementer`
- **Files:** `paddock/cli.py`, `paddock/updater.py`
- **Scope:**
  - Update `paddock/cli.py`:
    - Add `--force` (`action="store_true"`, default `False`, help `"Force CLI reinstall via uv even when current version already matches target release tag"`) to the `update` subparser (`p_update`) in `_build_parser()`.
    - Forward `force=args.force` into `updater.run_update(...)`.
  - Update `paddock/updater.py`:
    - Add keyword-only parameter `force: bool = False` to `run_update(...)`.
    - Update `_locked_update_payload(tool_spec, ref)` so `cmd_install = "paddock install --update"` (matching `_run_upgraded_install()`).
    - Compute the up-to-date fast-path condition in `run_update()` (after `--check` handling):
      `not plugins_only and not force and bool(target["is_release"]) and isinstance(target["tag"], str) and version_mod.compare_versions(target["tag"], __version__) == 0`.
    - When `dry_run` is `True`:
      - If the fast-path condition holds, omit `[dry-run] run: uv tool install --force ...`, begin `messages` with `f"[dry-run] Paddock CLI is already up to date (v{__version__}); skipping uv reinstall"`, and append `install_report.get("messages", [])` from `installer.install_targets(platform=platform, home_dir=effective_home, dry_run=True, paddock_home=paddock_home, repo=repo, update_existing=True)`.
      - Preserve existing `--dry-run` behavior for `--plugins-only`, `--main`, `--force`, and differing release tags.
    - When `not dry_run` and the fast-path condition holds:
      - Skip `_run_uv_upgrade()` (and any Windows self-update helper) and run `installer.install_targets(platform=platform, home_dir=effective_home, dry_run=False, paddock_home=paddock_home, repo=repo, update_existing=True)` in-process.
      - On success, emit and return `exit_code: 0`, `action: "update"`, `mode: "full"`, `status: "up-to-date"`, `ok: True`, `cli_skipped: True`, `current_version: __version__`, `target_ref: ref`, `target_tag: target["tag"]`, `ref_source: target["source"]`, `plugin_install: install_report`, and `messages: [f"Paddock CLI is already up to date (v{__version__}); synced plugins.", *install_report.get("messages", [])]`.
      - On `(ValueError, OSError, RuntimeError, FileNotFoundError)` during plugin sync, emit and return `action: "update"`, `mode: "full"`, `status: "error"`, `ok: False`, `exit_code: 1`, `target_ref: ref`, and `error: _redact_secrets(str(exc))`.
    - Preserve unchanged `--check` and `--plugins-only` handling, and proceed to CLI upgrade when `--main`, `--force`, or a different target version is active.
- **Acceptance:**
  - `python -m paddock.cli update --help` exits `0` and lists `--force`.
  - `python -c "import json, paddock; from unittest.mock import patch; from paddock import cli, updater, installer; tag=f'v{paddock.__version__}'; payload=updater._locked_update_payload('spec', tag); assert payload['recovery_commands'][1] == 'paddock install --update'; ..."` smoke check verifies: (1) up-to-date release skips `uv` and returns `status == 'up-to-date'`, `cli_skipped is True`, `exit_code == 0`, and `messages[0] == f'Paddock CLI is already up to date (v{paddock.__version__}); synced plugins.'`; (2) plugin sync failure on the fast path returns `status == 'error'`, `ok is False`, `exit_code == 1` with redacted token text; (3) `--dry-run` when up-to-date omits `uv tool install` and includes `[dry-run] Paddock CLI is already up to date`; and (4) `--force` bypasses the fast path and proceeds to upgrade.
  - `python -m pytest -q tests/test_paddock_cli.py -k "not test_update_windows_self_update_lock_leaves_plugins_untouched and not test_update_windows_uv_tool_self_invocation_skips_uv_and_leaves_plugins_untouched"` exits `0` (the 2 excluded tests assert legacy `"paddock install"` and are updated in Task 3).

### Task 2 — Implement Windows Detached Background Self-Update (`paddock/updater.py`)

- **Agent:** `paddock-implementer`
- **Files:** `paddock/updater.py`
- **Scope:**
  - In `paddock/updater.py`, when `_is_windows_uv_tool_self_invocation()` is `True` and a CLI upgrade is required (i.e., after `--check`, up-to-date fast path, `--dry-run`, and `--plugins-only`):
    - **Pre-flight checks:**
      - Verify `uv_bin = shutil.which("uv")`; if `None`, return the existing missing-`uv` error payload (`status: "error"`, `ok: False`, `exit_code: 1`, `error` mentioning `not found on PATH`).
      - Locate PowerShell via `ps_bin = shutil.which("pwsh") or shutil.which("powershell")`; if `None`, fall back to `_locked_update_payload(tool_spec, ref)`.
    - **Log & job directory resolution:**
      - Resolve `<effective_paddock_home>` in precedence order: explicit `paddock_home` -> `PADDOCK_HOME` env var -> `<effective_home or Path.home()>/.paddock`, checking `installer.agents._validate_raw_path_no_traversal` and `installer.agents._is_symlink_or_junction` on user-supplied/env paths, `.paddock`, and `logs` directory.
      - Create `<effective_paddock_home>/logs/` if needed and construct `log_path = logs_dir / f"update-{stamp}-{os.getpid()}.log"` using `YYYYMMDD-HHMMSS` format (only allowing the helper to create/append the log file once spawned, or avoiding stray empty logs on spawn failure).
    - **Private temp directory & job payload:**
      - Create `tmp_dir = Path(tempfile.mkdtemp(prefix="paddock-update-"))` containing `job.json` and static `run_update.ps1` (from a module-level constant).
      - Build `install_args` starting with `["install", "--update"]` plus forwarded `["--platform", platform]` (if set), `["--home", str(effective_home)]` (if `effective_home is not None and home_dir is not None`), and `["--repo", str(repo)]` (if set).
      - Serialize `job.json` via `json.dumps(..., indent=2, ensure_ascii=False)` with exact fields: `parent_pid` (`os.getpid()`), `uv_bin`, `tool_spec` (using hardcoded `GITHUB_REPO_URL` + validated release tag or literal `"main"`), `paddock_bin` (`shutil.which("paddock") or ""`), `install_args`, `paddock_home` (`str(effective_paddock_home)` when explicit `paddock_home is not None`, else `""`), and `log_path` (`str(log_path)`). Never write `GITHUB_TOKEN` or `GH_TOKEN` into `job.json` or `run_update.ps1`.
    - **Static `run_update.ps1` behavior:**
      - Accept `param([Parameter(Mandatory=$true)][string]$JobFile)` and load `job.json` via `Get-Content -LiteralPath $JobFile -Raw -Encoding UTF8 | ConvertFrom-Json`.
      - Poll every 200ms up to 30 seconds (`Get-Process -Id $job.parent_pid -ErrorAction SilentlyContinue`) until `parent_pid` exits.
      - Keep `$ErrorActionPreference = "Continue"` around native commands so `*>> $job.log_path` stderr output does not raise terminating `NativeCommandError` before `$LASTEXITCODE` checks on Windows PowerShell 5.1.
      - Execute `& $job.uv_bin tool install --force $job.tool_spec *>> $job.log_path` and verify `$LASTEXITCODE -eq 0` (on failure, record `step=uv-tool-install` and skip `paddock install`).
      - Set `$env:PADDOCK_HOME = $job.paddock_home` if `-not [string]::IsNullOrWhiteSpace($job.paddock_home)`.
      - Resolve `$paddockBin` from `$job.paddock_bin` if non-empty and `Test-Path -LiteralPath $job.paddock_bin`, else `(Get-Command paddock -ErrorAction SilentlyContinue).Source`; verify it exists (`step=locate-paddock` on failure) and run `& $paddockBin @($job.install_args) *>> $job.log_path`, checking `$LASTEXITCODE -eq 0` (`step=paddock-install` on failure). Never use `Invoke-Expression` or string-interpolated commands.
      - Append `PADDOCK_UPDATE_STATUS=OK` or `PADDOCK_UPDATE_STATUS=FAILED (step=<step>, exit=<code>)` to `$job.log_path`.
      - Delete the temporary directory containing `job.json` and `run_update.ps1` in a `finally` block while preserving `$job.log_path`.
    - **Detached spawn & output:**
      - Launch `subprocess.Popen` with `[ps_bin, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", str(script_path), "-JobFile", str(job_path)]`, `stdin=subprocess.DEVNULL`, `stdout=subprocess.DEVNULL`, `stderr=subprocess.DEVNULL`, `close_fds=True`, and `creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)`.
      - If staging files or `Popen` raises `OSError`, remove `tmp_dir` (`shutil.rmtree(tmp_dir, ignore_errors=True)`) and fall back to `_locked_update_payload(tool_spec, ref)`.
      - On successful spawn, emit and return `exit_code: 0`, `action: "update"`, `mode: "full"`, `status: "scheduled"`, `ok: True`, `detached: True`, `helper_pid: proc.pid`, `log_path: str(log_path)`, `current_version: __version__`, `target_ref: ref`, `target_tag: target["tag"]`, `ref_source: target["source"]`, and `messages: [f"Started background Paddock update (v{__version__} -> {ref}).", f"Log: {log_path}"]`.
    - Keep non-Windows / non-`uv-tool` synchronous `_run_uv_upgrade()` + `_run_upgraded_install()` untouched.
- **Acceptance:**
  - `python -c` smoke check (simulating Windows `uv tool` prefix, `GITHUB_TOKEN`/`GH_TOKEN`, mocked `shutil.which`, and mocked `subprocess.Popen`) verifies: (1) `job.json` contains all 7 expected fields with `paddock install --update` and forwarded flags and zero secrets; (2) `run_update.ps1` contains no `Invoke-Expression` and uses `& ...` + `ConvertFrom-Json`; (3) `Popen` receives the exact PowerShell flags, `DEVNULL` streams, `close_fds=True`, and `0x08000200` `creationflags`; (4) returned JSON payload matches spec Section 3.5 (`status == "scheduled"`, `ok is True`, `exit_code == 0`, `detached is True`, `helper_pid`, `log_path` under `<paddock_home>/logs/`); (5) `Popen` raising `OSError` deletes the `paddock-update-*` temp dir and returns `status == "locked"` with `paddock install --update`; and (6) on Windows hosts with `powershell`/`pwsh`, `[System.Management.Automation.Language.Parser]::ParseFile(...)` validates `run_update.ps1` with zero parse errors.
  - `python -m pytest -q tests/test_paddock_cli.py -k "not test_update_windows_self_update_lock_leaves_plugins_untouched and not test_update_windows_uv_tool_self_invocation_skips_uv_and_leaves_plugins_untouched"` exits `0`.

### Task 3 — Update and Expand `paddock update` Unit Tests (`tests/test_paddock_cli.py`)

- **Agent:** `paddock-implementer`
- **Files:** `tests/test_paddock_cli.py`
- **Scope:**
  - Update `test_update_windows_self_update_lock_leaves_plugins_untouched` and `test_update_windows_uv_tool_self_invocation_skips_uv_and_leaves_plugins_untouched` in `tests/test_paddock_cli.py` to expect `"paddock install --update"` in `recovery_commands` and stderr output (noting that the latter test simulates missing PowerShell so it tests the `locked` fallback).
  - Add cross-platform unit tests (no `pytest.skip` calls; works on both `ubuntu-latest` and `windows-latest`) covering every item in Spec Verification Plan:
    1. **Up-to-date fast path:** Target release tag matching `__version__` skips `uv` (assert `which("uv")` / `subprocess.run` never called) and syncs plugins in-process (`status == "up-to-date"`, `mode == "full"`, `ok is True`, `cli_skipped is True`, `exit_code == 0`, `messages[0] == f"Paddock CLI is already up to date (v{__version__}); synced plugins."`) in both `--json` and text modes; also test plugin sync error returning `status == "error"`, `ok is False`, `exit_code == 1` with redacted token output.
    2. **`--force` bypass:** Passing `--force` on an already-current release tag bypasses the fast path and runs `uv` (on non-self-invocation) or launches the detached helper (on Windows `uv tool` self-invocation).
    3. **`--dry-run` up-to-date:** Matching release tag with `--dry-run` (and without `--force`) omits `[dry-run] run: uv tool install --force ...`, includes `[dry-run] Paddock CLI is already up to date (v<ver>); skipping uv reinstall`, previews plugin sync without modifying files, and spawns no helper.
    4. **Windows detached self-update:** Under simulated Windows `uv tool` self-invocation (`pwsh` preferred over `powershell`, and `powershell` fallback when `pwsh` absent) with a newer tag, `--main`, or `--force`: verify staged `job.json` (`parent_pid`, `uv_bin`, `tool_spec`, `paddock_bin`, `install_args` including forwarded `--platform`/`--home`, `paddock_home`, `log_path`, zero `GITHUB_TOKEN`/`GH_TOKEN` secrets) and static `run_update.ps1` (no `Invoke-Expression`, uses `ConvertFrom-Json` and `& ...`, `finally` cleanup); verify `subprocess.Popen` args, `DEVNULL` streams, `close_fds=True`, and `0x00000200 | 0x08000000` flags; verify `status == "scheduled"`, `ok is True`, `exit_code == 0`, `detached is True`, `helper_pid`, `log_path` under `<effective_paddock_home>/logs/`, and stdout messages; verify `<effective_paddock_home>` precedence (`explicit` > `PADDOCK_HOME` > `home_dir/.paddock`).
    5. **Windows detached fallback & cleanup:** Both missing PowerShell (`which` returns `None` for `pwsh`/`powershell`) and `subprocess.Popen` raising `OSError` clean up the `paddock-update-*` temp dir (assert temp dir no longer exists) and fall back to `status == "locked"`, `exit_code == 1`, and `recovery_commands` ending in `"paddock install --update"`, leaving installed plugins untouched.
    6. **`--check` and `--plugins-only` invariance:** Verify `--check` (including when target matches `__version__`) and `--plugins-only` (including `--plugins-only --dry-run`) preserve existing output modes and payloads without running `uv` or spawning helpers.
- **Acceptance:**
  - `python -m pytest -q tests/test_paddock_cli.py` exits `0` with all tests passing and zero skipped assertions.

### Task 4 — Update `README.md` Update Documentation & Run Full Verification

- **Agent:** `paddock-implementer`
- **Files:** `README.md`
- **Scope:**
  - Update only the `### Update` section of `README.md` (`lines 57-87`) to reflect the implemented spec:
    - Document `--force` alongside `--check`, `--version vX.Y.Z`, `--main`, and `--plugins-only`, noting that `paddock update` skips `uv tool install --force` and syncs plugins in-process when the installed CLI already matches the target release tag unless `--force` is passed.
    - Update the `> **Windows note:**` callout to describe the detached background PowerShell helper for `uv tool`-installed `paddock.exe` self-updates (waiting for `paddock.exe` to exit, running `uv tool install --force ...` and `paddock install --update`, and writing a log to `~/.paddock/logs/update-*.log` or `$PADDOCK_HOME/logs/`), with manual `uv tool install --force ...` and `paddock install --update` commands shown as the fallback when PowerShell is unavailable or background launch fails.
  - Strictly preserve spec Non-Goals and existing `README.md` exclusions: do **not** edit `CHANGELOG.md`, bump versions, or introduce `import-claude`, `~/.claude/`, or `paddock memory`.
- **Acceptance:**
  - `python scripts/sync.py --check` prints `OK: zero sync drift` and exits `0`.
  - `python -m pytest -q` passes the full repository test suite (`exit 0`, zero failures, zero skipped assertions).
  - `python -c "from pathlib import Path; txt = Path('README.md').read_text(encoding='utf-8'); assert '--force' in txt and 'paddock install --update' in txt and '.paddock/logs/' in txt; assert all(tok not in txt for tok in ('import-claude', '~/.claude/', 'paddock memory')); print('OK')"` exits `0` and prints `OK`.
  - `git status --short` confirms `CHANGELOG.md`, `pyproject.toml`, and `paddock/__init__.py` remain unmodified.
