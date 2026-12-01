# Spec: Windows Self-Update & Up-to-Date Fast Path for `paddock update`

## Problem

1. **Windows self-update blocks every time:** Running `paddock update` from a `uv tool`-installed `paddock.exe` on Windows always aborts pre-flight with `status: "locked"` (`exit_code: 1`) and requires the user to manually copy-paste `uv tool install --force ...` and `paddock install`.
2. **Redundant CLI reinstall when already current:** Even when the installed `paddock` CLI already matches the target GitHub Release tag (e.g. `v0.4.0`), `paddock update` still invokes `uv tool install --force` (and blocks on Windows) instead of syncing plugins in-process.
3. **Recovery hint omission:** `_locked_update_payload()` prints `paddock install` without `--update`, whereas automated post-upgrade runs `paddock install --update`.

## Goals

- Allow `paddock update` on Windows to complete upgrades in a single command without blocking or requiring manual reinstall commands.
- Skip `uv tool install --force` on all platforms when the installed CLI version already matches the target release tag, syncing plugins in-process instead (with `--force` to override).
- Keep the terminal prompt clean on Windows (no popup console window, no interleaved stdout) by running the post-exit upgrade in a detached background helper that writes a persistent log file.
- Preserve existing behavior for `--check`, `--dry-run`, `--plugins-only`, `--json`, and missing-`uv` diagnostics.

## Non-Goals

- Changing how `paddock update` works on macOS/Linux when an upgrade is needed (remains synchronous in-process).
- Auto-cleaning corrupted `uv` caches (`uv cache clean` remains a user action when `uv` itself reports cache corruption).
- Bumping release versions or editing `CHANGELOG.md` (separate release step).

## Design

### 1. CLI Interface (`paddock/cli.py`)

Add `--force` to `paddock update`:

- `--force` (`action="store_true"`, default `False`): Force CLI reinstall via `uv` even when the current CLI version already matches the target release tag.
- Forward `force=args.force` to `updater.run_update(...)`.

### 2. Up-to-Date Fast Path (`paddock/updater.py`)

In `run_update()`:

- When `not plugins_only`, `not force`, `target["is_release"]` is `True`, `target["tag"]` is a string, and `version_mod.compare_versions(target["tag"], __version__) == 0`:
  - **Normal run:** Skip `_run_uv_upgrade()` and run `installer.install_targets(..., update_existing=True)` in-process.
    - Return `exit_code: 0`, `ok: True`, `status: "up-to-date"`, `mode: "full"`, `cli_skipped: True`, `current_version`, `target_ref`, `target_tag`, `ref_source`, `plugin_install`, and `messages` (starting with `"Paddock CLI is already up to date (v<ver>); synced plugins."`).
    - On plugin sync error, return `status: "error"`, `ok: False`, `exit_code: 1` with redacted error text.
  - **`--dry-run`:** Omit `[dry-run] run: uv tool install --force ...`, include `[dry-run] Paddock CLI is already up to date (v<ver>); skipping uv reinstall`, and preview plugin sync.
- When `--main` is passed (`target["is_release"]` is `False`) or `--force` is passed or target version differs from `__version__`: proceed to CLI upgrade.

### 3. Windows Detached Background Self-Update (`paddock/updater.py`)

When `_is_windows_uv_tool_self_invocation()` is `True` and a CLI upgrade is required:

1. **Pre-flight checks:**
   - Verify `uv` is on `PATH` (otherwise return existing missing-`uv` error payload).
   - Locate PowerShell executable: `shutil.which("pwsh") or shutil.which("powershell")`. If neither is found, fall back to `_locked_update_payload()`.
2. **Job & log staging:**
   - Resolve log directory `<effective_paddock_home>/logs/` (creating it if needed), where `<effective_paddock_home>` uses explicit `paddock_home`, `PADDOCK_HOME` env var, or `<effective_home or Path.home()>/.paddock`.
   - Create log path `update-<YYYYMMDD-HHMMSS>-<pid>.log`.
   - Create a private temp directory (`tempfile.mkdtemp(prefix="paddock-update-")`) containing:
     - `job.json`: structured parameters (`parent_pid`, `uv_bin`, `tool_spec`, `paddock_bin`, `install_args`, `paddock_home`, `log_path`).
     - `run_update.ps1`: static PowerShell script taking `-JobFile <path>`.
3. **Helper script behavior (`run_update.ps1`):**
   - Reads `job.json` via `Get-Content -Raw | ConvertFrom-Json`.
   - Waits up to 30 seconds (polling every 200ms) for `parent_pid` to exit so Windows releases file locks on `paddock.exe` and the `uv` tool venv.
   - Runs `& $job.uv_bin tool install --force $job.tool_spec *>> $job.log_path` and checks `$LASTEXITCODE -eq 0`.
   - Sets `$env:PADDOCK_HOME` if `job.paddock_home` is non-empty.
   - Resolves `paddock` binary (from `job.paddock_bin` if present on disk, else `(Get-Command paddock).Source`) and runs `& $paddockBin @installArgs *>> $job.log_path` where `installArgs` begins with `["install", "--update"]` plus any forwarded `--platform`, `--home`, `--repo` flags.
   - Appends a clear summary line (`PADDOCK_UPDATE_STATUS=OK` or `PADDOCK_UPDATE_STATUS=FAILED (step=<step>, exit=<code>)`) to the log.
   - In a `finally` block, deletes the temporary directory containing `job.json` and `run_update.ps1` (keeping the log file).
4. **Detached spawn:**
   - Launch via `subprocess.Popen` with:
     - `[ps_bin, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", str(script_path), "-JobFile", str(job_path)]`
     - `stdin=subprocess.DEVNULL`, `stdout=subprocess.DEVNULL`, `stderr=subprocess.DEVNULL`, `close_fds=True`
     - `creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW`
   - If `Popen` raises `OSError`, remove the temp directory and fall back to `_locked_update_payload()`.
5. **Parent output & exit:**
   - Return `exit_code: 0` immediately so Windows releases locks.
   - Payload shape:
     ```json
     {
       "action": "update",
       "mode": "full",
       "status": "scheduled",
       "ok": true,
       "exit_code": 0,
       "detached": true,
       "helper_pid": 12345,
       "log_path": "C:\\Users\\...\\.paddock\\logs\\update-20261201-171500-9999.log",
       "current_version": "0.4.0",
       "target_ref": "v0.4.1",
       "target_tag": "v0.4.1",
       "ref_source": "github-api",
       "messages": [
         "Started background Paddock update (v0.4.0 -> v0.4.1).",
         "Log: C:\\Users\\...\\.paddock\\logs\\update-20261201-171500-9999.log"
       ]
     }
     ```
   - Human-readable output prints `messages` to stdout and returns exit code `0`.

### 4. Recovery Fallback Improvement

- Update `_locked_update_payload()` so `cmd_install` is `"paddock install --update"` (matching `_run_upgraded_install()`).

## Security

- **No shell injection:** All dynamic values (`uv_bin`, `tool_spec`, `paddock_bin`, `install_args`, `paddock_home`, `log_path`, `parent_pid`) are serialized via `json.dumps()` and read in PowerShell with `ConvertFrom-Json`, executed using the call operator `& $bin @args` (never `Invoke-Expression` or string-interpolated shell commands).
- **Validated git ref:** `tool_spec` only uses hardcoded `GITHUB_REPO_URL` plus validated release tag (`version_mod.validate_release_tag()`) or literal `"main"`.
- **No secrets persisted:** `GITHUB_TOKEN` and `GH_TOKEN` are never written to `job.json` or `run_update.ps1`.
- **Bounded execution & cleanup:** Parent PID wait is capped at 30 seconds; temp script and job JSON are deleted in `finally`.

## Verification Plan

- Unit tests in `tests/test_paddock_cli.py`:
  1. Up-to-date release tag skips `uv` and syncs plugins in-process (`status == "up-to-date"`, `cli_skipped == True`, `exit_code == 0`).
  2. `--force` bypasses the up-to-date fast path and invokes `uv` (or Windows detached helper).
  3. `--dry-run` when up-to-date omits `uv tool install` and does not spawn any helper.
  4. Windows `uv tool` self-invocation with a newer release tag (or `--main` / `--force`) writes `job.json` and `run_update.ps1`, calls `Popen` with `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, and returns `status == "scheduled"`, `ok == True`, `exit_code == 0`, `detached == True`, and `log_path`.
  5. Windows detached spawn failure (`OSError` or missing PowerShell) cleans up temp dir and falls back to `status == "locked"` with `paddock install --update`.
  6. `--check` and `--plugins-only` behavior remains unchanged.
- Run `pytest tests/test_paddock_cli.py` and full test suite to verify zero regressions.
