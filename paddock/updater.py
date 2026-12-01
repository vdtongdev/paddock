"""Release updater for Paddock CLI and synced platform plugins."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from typing import Any
import urllib.error
import urllib.request

from paddock import __version__, installer, version as version_mod

GITHUB_REPO = "vdtongdev/paddock"
GITHUB_REPO_URL = "https://github.com/vdtongdev/paddock.git"
GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/vdtongdev/paddock/releases/latest"

_VALID_UPDATE_PLATFORMS: tuple[str, ...] = ("antigravity", "claude", "all")
_WINDOWS_CREATE_NEW_PROCESS_GROUP = 0x00000200
_WINDOWS_CREATE_NO_WINDOW = 0x08000000
_WINDOWS_LOCK_MARKERS: tuple[str, ...] = (
    "winerror 5",
    "winerror 32",
    "os error 5",
    "os error 32",
    "being used by another process",
    "access is denied",
)
_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+|bearer\s+)(\S+)")
_GH_TOKEN_RE = re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]+\b")

_WINDOWS_UPDATE_SCRIPT = r"""param([Parameter(Mandatory=$true)][string]$JobFile)

$ErrorActionPreference = "Stop"
$PSDefaultParameterValues["Out-File:Encoding"] = "utf8"
$tmpDir = Split-Path -Parent $JobFile
$logPath = $null
$step = "init"
$statusLine = $null

try {
    $job = Get-Content -LiteralPath $JobFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($null -eq $job) {
        throw "Empty update job payload."
    }
    $ErrorActionPreference = "Continue"
    $logPath = [string]$job.log_path

    $step = "wait-parent"
    if ($null -ne $job.parent_pid) {
        $deadline = [DateTime]::UtcNow.AddSeconds(30)
        while ([DateTime]::UtcNow -lt $deadline) {
            $parentProc = Get-Process -Id $job.parent_pid -ErrorAction SilentlyContinue
            if ($null -eq $parentProc) {
                break
            }
            Start-Sleep -Milliseconds 200
        }
    }

    $step = "uv-tool-install"
    $global:LASTEXITCODE = 0
    & $job.uv_bin tool install --force $job.tool_spec *>> $job.log_path
    if ($LASTEXITCODE -ne 0) {
        $uvExit = if ($null -eq $LASTEXITCODE) { 1 } else { [int]$LASTEXITCODE }
        $statusLine = "PADDOCK_UPDATE_STATUS=FAILED (step=uv-tool-install, exit=$uvExit)"
    } else {
        if (-not [string]::IsNullOrWhiteSpace($job.paddock_home)) {
            $env:PADDOCK_HOME = $job.paddock_home
        }

        $step = "locate-paddock"
        $paddockBin = $null
        if (-not [string]::IsNullOrWhiteSpace($job.paddock_bin) -and (Test-Path -LiteralPath $job.paddock_bin)) {
            $paddockBin = $job.paddock_bin
        } else {
            $paddockBin = (Get-Command paddock -ErrorAction SilentlyContinue).Source
        }

        if ([string]::IsNullOrWhiteSpace($paddockBin) -or -not (Test-Path -LiteralPath $paddockBin)) {
            $statusLine = "PADDOCK_UPDATE_STATUS=FAILED (step=locate-paddock, exit=1)"
        } else {
            $step = "paddock-install"
            $global:LASTEXITCODE = 0
            & $paddockBin @($job.install_args) *>> $job.log_path
            if ($LASTEXITCODE -ne 0) {
                $installExit = if ($null -eq $LASTEXITCODE) { 1 } else { [int]$LASTEXITCODE }
                $statusLine = "PADDOCK_UPDATE_STATUS=FAILED (step=paddock-install, exit=$installExit)"
            } else {
                $statusLine = "PADDOCK_UPDATE_STATUS=OK"
            }
        }
    }
} catch {
    $errText = $_.Exception.Message
    if (-not [string]::IsNullOrWhiteSpace($logPath) -and -not [string]::IsNullOrWhiteSpace($errText)) {
        Add-Content -LiteralPath $logPath -Value $errText -Encoding UTF8 -ErrorAction SilentlyContinue
    }
    $failExit = if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { [int]$LASTEXITCODE } else { 1 }
    $statusLine = "PADDOCK_UPDATE_STATUS=FAILED (step=$step, exit=$failExit)"
} finally {
    if (-not [string]::IsNullOrWhiteSpace($logPath) -and -not [string]::IsNullOrWhiteSpace($statusLine)) {
        Add-Content -LiteralPath $logPath -Value $statusLine -Encoding UTF8 -ErrorAction SilentlyContinue
    }
    if (-not [string]::IsNullOrWhiteSpace($tmpDir) -and (Test-Path -LiteralPath $tmpDir)) {
        Remove-Item -LiteralPath $tmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
"""


def _github_token() -> str:
    for env_name in ("GITHUB_TOKEN", "GH_TOKEN"):
        raw = os.environ.get(env_name, "").strip()
        if raw and "\n" not in raw and "\r" not in raw and "\x00" not in raw:
            return raw
    return ""


def _redact_secrets(text: str) -> str:
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _GH_TOKEN_RE.sub("[REDACTED]", cleaned)
    for env_name in ("GITHUB_TOKEN", "GH_TOKEN"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            cleaned = cleaned.replace(raw, "[REDACTED]")
    return cleaned


def _is_windows_lock_error(text: str, exc: BaseException | None = None) -> bool:
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (5, 32):
        return True
    lowered = text.lower()
    return any(marker in lowered for marker in _WINDOWS_LOCK_MARKERS)


def _format_urllib_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            return f"HTTP {exc.code}: {exc.reason}"
        finally:
            close_fn = getattr(exc, "close", None)
            if callable(close_fn):
                close_fn()
    if isinstance(exc, urllib.error.URLError):
        return f"network error: {exc.reason}"
    return str(exc)


def _read_urlopen_text(req: urllib.request.Request, *, timeout: float = 15.0) -> str:
    opener_res = urllib.request.urlopen(req, timeout=timeout)
    if hasattr(opener_res, "__enter__") and hasattr(opener_res, "__exit__"):
        with opener_res as resp:
            raw = resp.read()
    else:
        try:
            raw = opener_res.read()
        finally:
            close_fn = getattr(opener_res, "close", None)
            if callable(close_fn):
                close_fn()
    if isinstance(raw, bytes):
        return raw.decode("utf-8")
    if isinstance(raw, str):
        return raw
    raise ValueError("Unexpected response payload type from GitHub API")


def _extract_release_tag(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("GitHub release payload must be a JSON object")
    raw_tag = payload.get("tag_name")
    if not isinstance(raw_tag, str) or not raw_tag.strip():
        raise ValueError("GitHub release payload missing 'tag_name'")
    return version_mod.validate_release_tag(raw_tag.strip())


def _fetch_latest_via_urllib() -> dict[str, Any]:
    if not GITHUB_LATEST_RELEASE_API.startswith("https://api.github.com/"):
        raise ValueError("Invalid GitHub API URL")
    headers: dict[str, str] = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"paddock/{__version__}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = _github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(GITHUB_LATEST_RELEASE_API, headers=headers)
    body = _read_urlopen_text(req, timeout=15.0)
    data = json.loads(body)
    tag = _extract_release_tag(data)
    return {
        "ref": tag,
        "tag": tag,
        "source": "github-api",
        "is_release": True,
    }


def _fetch_latest_via_gh(gh_bin: str) -> dict[str, Any]:
    proc = subprocess.run(
        [gh_bin, "api", f"repos/{GITHUB_REPO}/releases/latest"],
        shell=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        detail = _redact_secrets((proc.stderr or proc.stdout).strip()) or f"exit {proc.returncode}"
        raise RuntimeError(f"gh api exited {proc.returncode}: {detail}")
    data = json.loads(proc.stdout)
    tag = _extract_release_tag(data)
    return {
        "ref": tag,
        "tag": tag,
        "source": "gh-cli",
        "is_release": True,
    }


def resolve_target_ref(*, version: str | None = None, use_main: bool = False) -> dict[str, Any]:
    """Resolve target git ref from `--version`, `--main`, or latest GitHub Release."""
    if version is not None and use_main:
        raise ValueError("Cannot combine --version and --main")

    if version is not None:
        tag = version_mod.validate_release_tag(version)
        return {
            "ref": tag,
            "tag": tag,
            "source": "version",
            "is_release": True,
        }

    if use_main:
        return {
            "ref": "main",
            "tag": None,
            "source": "main",
            "is_release": False,
        }

    try:
        return _fetch_latest_via_urllib()
    except (
        urllib.error.URLError,
        urllib.error.HTTPError,
        OSError,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        ValueError,
    ) as urllib_exc:
        urllib_err = _redact_secrets(_format_urllib_error(urllib_exc))

    gh_bin = shutil.which("gh")
    if gh_bin is None:
        raise RuntimeError(
            f"Unable to resolve latest release from {GITHUB_LATEST_RELEASE_API} ({urllib_err}), "
            "and `gh` CLI is not installed on PATH. Check network connectivity, set GITHUB_TOKEN/GH_TOKEN, "
            "or pass --version <vX.Y.Z> / --main."
        )

    try:
        return _fetch_latest_via_gh(gh_bin)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError, RuntimeError) as gh_exc:
        gh_err = _redact_secrets(str(gh_exc))
        raise RuntimeError(
            f"Unable to resolve latest release via GitHub API ({urllib_err}) or `gh api` fallback "
            f"({gh_err}). Check network connectivity or pass --version <vX.Y.Z> / --main."
        ) from None


def _build_check_payload(target: dict[str, Any]) -> dict[str, Any]:
    target_tag = target["tag"]
    if target["is_release"] and isinstance(target_tag, str):
        cmp_val = version_mod.compare_versions(target_tag, __version__)
        newer = version_mod.is_newer_version(target_tag, __version__)
        status = "update-available" if newer else ("up-to-date" if cmp_val == 0 else "older-target")
        return {
            "action": "update",
            "mode": "check",
            "status": status,
            "ok": True,
            "exit_code": 0,
            "current_version": __version__,
            "target_ref": target["ref"],
            "target_tag": target_tag,
            "ref_source": target["source"],
            "update_available": newer,
        }
    return {
        "action": "update",
        "mode": "check",
        "status": "branch-target",
        "ok": True,
        "exit_code": 0,
        "current_version": __version__,
        "target_ref": target["ref"],
        "target_tag": None,
        "ref_source": target["source"],
        "update_available": None,
    }


def _emit_payload(payload: dict[str, Any], *, json_output: bool, stream=None) -> None:
    if json_output:
        target_stream = sys.stdout if stream is None else stream
        print(json.dumps(payload, indent=2, ensure_ascii=False), file=target_stream)
        return

    out_stream = sys.stdout if stream is None else stream
    err_stream = sys.stderr if stream is None else stream
    exit_code = int(payload.get("exit_code", 0))
    dest = out_stream if exit_code == 0 else err_stream

    if payload.get("mode") == "check":
        status = payload["status"]
        cur = payload["current_version"]
        ref = payload["target_ref"]
        if status == "update-available":
            print(f"Update available: {cur} -> {ref} (source: {payload['ref_source']})", file=dest)
        elif status == "up-to-date":
            print(f"Paddock is up to date (v{cur}; latest: {ref}).", file=dest)
        elif status == "older-target":
            print(f"Current version v{cur} is newer than target {ref}.", file=dest)
        else:
            print(f"Current version v{cur}; target branch ref: {ref}.", file=dest)
        return

    if payload.get("status") == "locked":
        print(payload["error"], file=err_stream)
        for line in payload["recovery_commands"]:
            print(line, file=err_stream)
        return

    if exit_code != 0:
        print(f"error: {payload.get('error', 'Update failed')}", file=err_stream)
        return

    for line in payload.get("messages", []):
        print(line, file=out_stream)


def _validate_update_options(
    *,
    platform: str | None,
    home_dir: Path | str | None,
) -> Path | None:
    if platform is not None and platform not in _VALID_UPDATE_PLATFORMS:
        raise ValueError(
            f"Unsupported platform {platform!r}; expected 'antigravity', 'claude', or 'all'"
        )
    if home_dir is not None:
        return installer._resolve_home_dir(home_dir)
    return None


def _subprocess_env(paddock_home: Path | str | None) -> dict[str, str] | None:
    if paddock_home is None:
        return None
    env = os.environ.copy()
    env["PADDOCK_HOME"] = str(paddock_home)
    return env


def _locked_update_payload(tool_spec: str, ref: str) -> dict[str, Any]:
    """Build the `locked` payload emitted when Windows cannot overwrite the running CLI."""
    cmd_upgrade = f"uv tool install --force {tool_spec}"
    cmd_install = "paddock install --update"
    return {
        "action": "update",
        "mode": "full",
        "status": "locked",
        "ok": False,
        "exit_code": 1,
        "target_ref": ref,
        "error": (
            "Cannot overwrite running paddock executable while it is in use. "
            "Installed plugins were not modified. Run these commands to finish updating:"
        ),
        "recovery_commands": [cmd_upgrade, cmd_install],
        "instructions": f"{cmd_upgrade}\n{cmd_install}",
    }


def _is_paddock_uv_receipt(prefix: Path) -> bool:
    """Inspect `prefix / 'uv-receipt.toml'` to see if it belongs to a `paddock` `uv tool` install."""
    receipt_path = prefix / "uv-receipt.toml"
    is_paddock_dir = prefix.name.lower() == "paddock"
    try:
        if not receipt_path.is_file():
            return False
        data = tomllib.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return is_paddock_dir

    tool = data.get("tool")
    if not isinstance(tool, dict):
        return False

    entrypoints = tool.get("entrypoints")
    if isinstance(entrypoints, list):
        for entry in entrypoints:
            if isinstance(entry, dict) and (
                entry.get("name") == "paddock" or entry.get("from") == "paddock"
            ):
                return True

    if is_paddock_dir:
        requirements = tool.get("requirements")
        if isinstance(requirements, list):
            for req in requirements:
                if isinstance(req, dict) and req.get("name") == "paddock":
                    return True

    return False


def _is_windows_uv_tool_self_invocation() -> bool:
    """Return True when running on Windows inside a `uv tool`-installed `paddock` environment."""
    if sys.platform != "win32":
        return False

    prefixes: list[Path] = []
    if sys.prefix:
        prefixes.append(Path(sys.prefix))
    if sys.executable:
        exe_prefix = Path(sys.executable).parent.parent
        if exe_prefix not in prefixes:
            prefixes.append(exe_prefix)

    return any(_is_paddock_uv_receipt(prefix) for prefix in prefixes)


def _missing_uv_payload(ref: str) -> dict[str, Any]:
    """Build the error payload emitted when `uv` is not available on `PATH`."""
    return {
        "action": "update",
        "mode": "full",
        "status": "error",
        "ok": False,
        "exit_code": 1,
        "target_ref": ref,
        "error": (
            "uv is required to upgrade the paddock CLI (not found on PATH). "
            "Install uv (https://docs.astral.sh/uv/) or run `paddock update --plugins-only`."
        ),
    }


def _validate_non_symlink_dir(path: Path, *, label: str) -> Path:
    if installer.agents._is_symlink_or_junction(path):
        raise ValueError(f"Refusing symlinked {label} directory: {path}")
    if path.exists() and not path.is_dir():
        raise ValueError(f"Expected {label} directory, found non-directory: {path}")
    return path.resolve()


def _resolve_windows_paddock_home(
    effective_home: Path | None,
    paddock_home: Path | str | None,
) -> Path:
    """Resolve `<effective_paddock_home>` safely for Windows self-update logs."""
    if paddock_home is not None:
        raw_ph = installer.agents._validate_raw_path_no_traversal(paddock_home, label="paddock_home")
        return _validate_non_symlink_dir(raw_ph, label="paddock_home")

    raw_env = os.environ.get("PADDOCK_HOME", "")
    if raw_env.strip() or ("\x00" in raw_env or "\n" in raw_env or "\r" in raw_env):
        env_arg = raw_env if ("\x00" in raw_env or "\n" in raw_env or "\r" in raw_env) else raw_env.strip()
        raw_ph = installer.agents._validate_raw_path_no_traversal(env_arg, label="PADDOCK_HOME")
        return _validate_non_symlink_dir(raw_ph, label="PADDOCK_HOME")

    if effective_home is not None:
        base_home = _validate_non_symlink_dir(effective_home, label="home")
    else:
        raw_home = installer.agents._validate_raw_path_no_traversal(Path.home(), label="home")
        base_home = _validate_non_symlink_dir(raw_home, label="home")

    return _validate_non_symlink_dir(base_home / ".paddock", label="Paddock home")


def _prepare_windows_update_log_path(effective_paddock_home: Path) -> Path:
    """Validate and create `<effective_paddock_home>/logs/` and return the helper log path."""
    logs_dir = effective_paddock_home / "logs"
    if installer.agents._is_symlink_or_junction(logs_dir):
        raise ValueError(f"Refusing symlinked update logs directory: {logs_dir}")
    if logs_dir.exists() and not logs_dir.is_dir():
        raise ValueError(f"Expected update logs directory, found non-directory: {logs_dir}")

    logs_dir.mkdir(parents=True, exist_ok=True)
    resolved_logs_dir = logs_dir.resolve()
    if resolved_logs_dir.parent != effective_paddock_home or resolved_logs_dir.name != "logs":
        raise ValueError(f"Update logs directory escapes Paddock home: {resolved_logs_dir}")

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    log_path = resolved_logs_dir / f"update-{stamp}-{os.getpid()}.log"
    if installer.agents._is_symlink_or_junction(log_path):
        raise ValueError(f"Refusing symlinked update log file: {log_path}")
    return log_path


def _build_validated_tool_spec(target: dict[str, Any]) -> str:
    """Build `git+<GITHUB_REPO_URL>@<ref>` from validated release tag or literal `'main'`."""
    ref = str(target["ref"])
    if not target.get("is_release") and ref == "main":
        validated_ref = "main"
    else:
        validated_ref = version_mod.validate_release_tag(ref)
    return f"git+{GITHUB_REPO_URL}@{validated_ref}"


def _run_windows_detached_update(
    *,
    target: dict[str, Any],
    platform: str | None,
    effective_home: Path | None,
    home_dir: Path | str | None,
    paddock_home: Path | str | None,
    repo: Path | str | None,
) -> dict[str, Any]:
    """Stage job files and spawn a detached PowerShell updater for Windows `uv tool` installs."""
    ref = str(target["ref"])
    tool_spec = _build_validated_tool_spec(target)

    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return _missing_uv_payload(ref)

    ps_bin = shutil.which("pwsh") or shutil.which("powershell")
    if ps_bin is None:
        return _locked_update_payload(tool_spec, ref)

    try:
        effective_paddock_home = _resolve_windows_paddock_home(effective_home, paddock_home)
        log_path = _prepare_windows_update_log_path(effective_paddock_home)
    except ValueError as exc:
        return {
            "action": "update",
            "mode": "full",
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "target_ref": ref,
            "error": _redact_secrets(str(exc)),
        }
    except OSError:
        return _locked_update_payload(tool_spec, ref)

    install_args: list[str] = ["install", "--update"]
    if platform is not None:
        install_args.extend(["--platform", platform])
    if effective_home is not None and home_dir is not None:
        install_args.extend(["--home", str(effective_home)])
    if repo is not None:
        install_args.extend(["--repo", str(repo)])

    job_payload: dict[str, Any] = {
        "parent_pid": os.getpid(),
        "uv_bin": uv_bin,
        "tool_spec": tool_spec,
        "paddock_bin": shutil.which("paddock") or "",
        "install_args": install_args,
        "paddock_home": str(effective_paddock_home) if paddock_home is not None else "",
        "log_path": str(log_path),
    }

    tmp_dir: Path | None = None
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix="paddock-update-"))
        job_path = tmp_dir / "job.json"
        script_path = tmp_dir / "run_update.ps1"
        job_path.write_text(
            json.dumps(job_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        script_path.write_text(_WINDOWS_UPDATE_SCRIPT, encoding="utf-8")

        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", _WINDOWS_CREATE_NEW_PROCESS_GROUP)
            | getattr(subprocess, "CREATE_NO_WINDOW", _WINDOWS_CREATE_NO_WINDOW)
        )
        proc = subprocess.Popen(
            [
                ps_bin,
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                "-JobFile",
                str(job_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=creationflags,
        )
    except OSError:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return _locked_update_payload(tool_spec, ref)

    return {
        "action": "update",
        "mode": "full",
        "status": "scheduled",
        "ok": True,
        "exit_code": 0,
        "detached": True,
        "helper_pid": proc.pid,
        "log_path": str(log_path),
        "current_version": __version__,
        "target_ref": ref,
        "target_tag": target["tag"],
        "ref_source": target["source"],
        "messages": [
            f"Started background Paddock update (v{__version__} -> {ref}).",
            f"Log: {log_path}",
        ],
    }


def _run_uv_upgrade(tool_spec: str, ref: str) -> dict[str, Any] | None:
    """Run `uv tool install --force <tool_spec>` and return an error payload on failure, else `None`."""
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return _missing_uv_payload(ref)

    if _is_windows_uv_tool_self_invocation():
        return _locked_update_payload(tool_spec, ref)

    uv_cmd = [uv_bin, "tool", "install", "--force", tool_spec]
    uv_exc: BaseException | None = None
    uv_stdout = ""
    uv_stderr = ""
    uv_rc = 1
    try:
        uv_proc = subprocess.run(
            uv_cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        uv_rc = uv_proc.returncode
        uv_stdout = uv_proc.stdout or ""
        uv_stderr = uv_proc.stderr or ""
    except OSError as exc:
        uv_exc = exc

    if uv_exc is None and uv_rc == 0:
        return None

    combined = _redact_secrets(
        "\n".join(part for part in (uv_stdout, uv_stderr, str(uv_exc or "")) if part)
    )
    if _is_windows_lock_error(combined, uv_exc):
        return _locked_update_payload(tool_spec, ref)

    detail = _redact_secrets((uv_stderr or uv_stdout or str(uv_exc or "")).strip()) or f"exit {uv_rc}"
    return {
        "action": "update",
        "mode": "full",
        "status": "error",
        "ok": False,
        "exit_code": 1,
        "target_ref": ref,
        "error": f"uv tool install --force {tool_spec} failed: {detail}",
    }


def _run_upgraded_install(
    *,
    target: dict[str, Any],
    platform: str | None,
    effective_home: Path | None,
    home_dir: Path | str | None,
    paddock_home: Path | str | None,
    repo: Path | str | None,
    json_output: bool,
) -> dict[str, Any]:
    """Invoke the newly upgraded `paddock install` binary so plugins install from the new bundle."""
    ref = str(target["ref"])
    paddock_bin = shutil.which("paddock")
    if paddock_bin is None:
        return {
            "action": "update",
            "mode": "full",
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "target_ref": ref,
            "error": (
                f"Upgraded paddock to {ref}, but `paddock` was not found on PATH. "
                "Add uv's tool bin directory to PATH and run: paddock install"
            ),
        }

    install_cmd = [paddock_bin, "install", "--update"]
    if platform is not None:
        install_cmd.extend(["--platform", platform])
    if effective_home is not None and home_dir is not None:
        install_cmd.extend(["--home", str(effective_home)])
    if repo is not None:
        install_cmd.extend(["--repo", str(repo)])
    if json_output:
        install_cmd.append("--json")

    try:
        install_proc = subprocess.run(
            install_cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_subprocess_env(paddock_home),
            timeout=180,
        )
    except OSError as exc:
        return {
            "action": "update",
            "mode": "full",
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "target_ref": ref,
            "error": f"Failed to run upgraded paddock install: {_redact_secrets(str(exc))}",
        }

    if install_proc.returncode != 0:
        detail = _redact_secrets((install_proc.stderr or install_proc.stdout).strip()) or (
            f"exit {install_proc.returncode}"
        )
        return {
            "action": "update",
            "mode": "full",
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "target_ref": ref,
            "error": f"Upgraded paddock install failed: {detail}",
        }

    plugin_report: Any = None
    messages = [f"Upgraded paddock CLI to {ref} (source: {target['source']})"]
    raw_out = (install_proc.stdout or "").strip()
    if json_output and raw_out:
        try:
            plugin_report = json.loads(raw_out)
        except json.JSONDecodeError:
            plugin_report = {"raw_output": raw_out}
    elif raw_out:
        messages.extend(raw_out.splitlines())

    return {
        "action": "update",
        "mode": "full",
        "status": "updated",
        "ok": True,
        "exit_code": 0,
        "current_version": __version__,
        "target_ref": ref,
        "target_tag": target["tag"],
        "ref_source": target["source"],
        "plugin_install": plugin_report,
        "messages": messages,
    }


def _sync_plugins_in_process(
    *,
    mode: str,
    ref: str,
    platform: str | None,
    effective_home: Path | None,
    paddock_home: Path | str | None,
    repo: Path | str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Run in-process plugin sync and return `(install_report, error_payload)`."""
    try:
        install_report = installer.install_targets(
            platform=platform,
            home_dir=effective_home,
            dry_run=False,
            paddock_home=paddock_home,
            repo=repo,
            update_existing=True,
        )
    except (ValueError, OSError, RuntimeError, FileNotFoundError) as exc:
        return None, {
            "action": "update",
            "mode": mode,
            "status": "error",
            "ok": False,
            "exit_code": 1,
            "target_ref": ref,
            "error": _redact_secrets(str(exc)),
        }
    return install_report, None


def run_update(
    *,
    check: bool = False,
    version: str | None = None,
    use_main: bool = False,
    platform: str | None = None,
    plugins_only: bool = False,
    force: bool = False,
    dry_run: bool = False,
    home_dir: Path | str | None = None,
    paddock_home: Path | str | None = None,
    repo: Path | str | None = None,
    json_output: bool = False,
) -> int:
    """Resolve release ref, upgrade Paddock via `uv`, and sync installed platform plugins."""
    try:
        effective_home = _validate_update_options(platform=platform, home_dir=home_dir)
        if check or not plugins_only or version is not None or use_main:
            target = resolve_target_ref(version=version, use_main=use_main)
        else:
            local_tag = f"v{__version__}"
            target = {
                "ref": local_tag,
                "tag": local_tag,
                "source": "local",
                "is_release": True,
            }
    except (ValueError, OSError, RuntimeError) as exc:
        err_msg = _redact_secrets(str(exc))
        if json_output:
            print(json.dumps({"error": err_msg}, indent=2, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1

    if check:
        payload = _build_check_payload(target)
        _emit_payload(payload, json_output=json_output)
        return 0

    ref = str(target["ref"])
    tool_spec = f"git+{GITHUB_REPO_URL}@{ref}"
    up_to_date = (
        not plugins_only
        and not force
        and bool(target["is_release"])
        and isinstance(target["tag"], str)
        and version_mod.compare_versions(target["tag"], __version__) == 0
    )

    if dry_run:
        messages: list[str] = []
        if up_to_date:
            messages.append(
                f"[dry-run] Paddock CLI is already up to date (v{__version__}); skipping uv reinstall"
            )
        elif not plugins_only:
            messages.append(f"[dry-run] run: uv tool install --force {tool_spec}")
        install_report = installer.install_targets(
            platform=platform,
            home_dir=effective_home,
            dry_run=True,
            paddock_home=paddock_home,
            repo=repo,
            update_existing=True,
        )
        messages.extend(install_report.get("messages", []))
        payload = {
            "action": "update",
            "mode": "dry-run",
            "status": "dry-run",
            "ok": True,
            "exit_code": 0,
            "dry_run": True,
            "plugins_only": plugins_only,
            "current_version": __version__,
            "target_ref": ref,
            "target_tag": target["tag"],
            "ref_source": target["source"],
            "plugin_install": install_report,
            "messages": messages,
        }
        _emit_payload(payload, json_output=json_output)
        return 0

    if plugins_only:
        install_report, err_payload = _sync_plugins_in_process(
            mode="plugins-only",
            ref=ref,
            platform=platform,
            effective_home=effective_home,
            paddock_home=paddock_home,
            repo=repo,
        )
        if err_payload is not None or install_report is None:
            _emit_payload(err_payload or {}, json_output=json_output)
            return 1

        payload = {
            "action": "update",
            "mode": "plugins-only",
            "status": "updated",
            "ok": True,
            "exit_code": 0,
            "plugins_only": True,
            "current_version": __version__,
            "target_ref": ref,
            "target_tag": target["tag"],
            "plugin_install": install_report,
            "messages": install_report.get("messages", []),
        }
        _emit_payload(payload, json_output=json_output)
        return 0

    if up_to_date:
        install_report, err_payload = _sync_plugins_in_process(
            mode="full",
            ref=ref,
            platform=platform,
            effective_home=effective_home,
            paddock_home=paddock_home,
            repo=repo,
        )
        if err_payload is not None or install_report is None:
            _emit_payload(err_payload or {}, json_output=json_output)
            return 1

        payload = {
            "action": "update",
            "mode": "full",
            "status": "up-to-date",
            "ok": True,
            "exit_code": 0,
            "cli_skipped": True,
            "current_version": __version__,
            "target_ref": ref,
            "target_tag": target["tag"],
            "ref_source": target["source"],
            "plugin_install": install_report,
            "messages": [
                f"Paddock CLI is already up to date (v{__version__}); synced plugins.",
                *install_report.get("messages", []),
            ],
        }
        _emit_payload(payload, json_output=json_output)
        return 0

    if _is_windows_uv_tool_self_invocation():
        payload = _run_windows_detached_update(
            target=target,
            platform=platform,
            effective_home=effective_home,
            home_dir=home_dir,
            paddock_home=paddock_home,
            repo=repo,
        )
        _emit_payload(payload, json_output=json_output)
        return int(payload["exit_code"])

    err_payload = _run_uv_upgrade(tool_spec, ref)
    if err_payload is not None:
        _emit_payload(err_payload, json_output=json_output)
        return 1

    payload = _run_upgraded_install(
        target=target,
        platform=platform,
        effective_home=effective_home,
        home_dir=home_dir,
        paddock_home=paddock_home,
        repo=repo,
        json_output=json_output,
    )
    _emit_payload(payload, json_output=json_output)
    return int(payload["exit_code"])
