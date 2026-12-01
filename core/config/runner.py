# /// script
# requires-python = ">=3.12"
# ///
"""Paddock external CLI runner execution wrapper, preflight checks, and `dsh` adapter."""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass, field
import datetime
import errno
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Any


def _find_loaded_module(module_names: tuple[str, ...], target_path: Path):
    resolved_target = target_path.resolve()
    for name in module_names:
        existing = sys.modules.get(name)
        existing_file = getattr(existing, "__file__", None)
        if existing is not None and existing_file:
            try:
                if Path(existing_file).resolve() == resolved_target:
                    return existing
            except OSError:
                pass
    return None


def _load_sibling_or_repo_module(
    mod_name: str,
    sibling_path: Path | None,
    repo_pkg: str,
):
    """Load `memory` or `models` cleanly from sibling `paddock_core/` or repo `core/`."""
    here = Path(__file__).resolve().parent
    flat_layout = (here / "memory.py").is_file()
    candidates = [
        "__main__",
        mod_name,
        f"paddock_{mod_name}_local",
        f"{repo_pkg}.{mod_name}",
    ]
    if __package__:
        candidates.insert(1, f"{__package__}.{mod_name}")

    if flat_layout and sibling_path is not None and sibling_path.is_file():
        resolved_sibling = sibling_path.resolve()
        loaded = _find_loaded_module(tuple(candidates), resolved_sibling)
        if loaded is not None:
            return loaded
        local_name = f"paddock_{mod_name}_local"
        spec = importlib.util.spec_from_file_location(local_name, resolved_sibling)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load {mod_name} from {resolved_sibling}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[local_name] = mod
        sys.modules.setdefault(mod_name, mod)
        spec.loader.exec_module(mod)
        return mod

    repo_root = here.parents[1]
    repo_target = repo_root / repo_pkg.replace(".", "/") / f"{mod_name}.py"
    if repo_target.is_file():
        loaded = _find_loaded_module(tuple(candidates), repo_target)
        if loaded is not None:
            return loaded
        if str(repo_root) not in sys.path:
            sys.path.insert(0, str(repo_root))
        return importlib.import_module(f"{repo_pkg}.{mod_name}")

    raise ImportError(f"Unable to locate Paddock {mod_name}.py")


def _import_memory():
    here = Path(__file__).resolve().parent
    sibling = here / "memory.py"
    if sibling.is_file():
        return _load_sibling_or_repo_module("memory", sibling, "core.memory")
    repo_mem = here.parent / "memory" / "memory.py"
    if repo_mem.is_file():
        return _load_sibling_or_repo_module("memory", None, "core.memory")
    raise ImportError("Unable to locate Paddock memory.py")


def _import_models():
    here = Path(__file__).resolve().parent
    sibling = here / "models.py"
    if sibling.is_file():
        return _load_sibling_or_repo_module("models", sibling, "core.config")
    raise ImportError("Unable to locate Paddock models.py")


memory = _import_memory()
models = _import_models()

MAX_POSITIONAL_PROMPT_CHARS = 24_000
MAX_COMMAND_LINE_CHARS = 28_000
DEFAULT_LOG_TAIL_CHARS = 2_000
DEFAULT_LOG_TAIL_LINES = 30
PROBE_TIMEOUT_SECONDS = 30
GIT_CMD_TIMEOUT_SECONDS = 15
VALID_EXECUTION_MODES: tuple[str, ...] = ("quick", "diagnose", "git", "lookup")

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_FILE_ATTRIBUTE_OFFLINE = getattr(stat, "FILE_ATTRIBUTE_OFFLINE", 0x1000)
_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
_CLOUD_REPARSE_ATTR_MASK = (
    _FILE_ATTRIBUTE_OFFLINE
    | _FILE_ATTRIBUTE_RECALL_ON_OPEN
    | _FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
_IO_REPARSE_TAG_ONEDRIVE = 0x80000021
_IO_REPARSE_TAG_CLOUD_MASK = 0xFFFF0FFF
_IO_REPARSE_TAG_CLOUD_BASE = 0x9000001A

_DRIVE_ONLY_RE = re.compile(r"\A(?:[A-Za-z]:[\\/]?|/+)\Z")
_ENV_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|client[_-]?secret|password)"
    r"(\s*[=:]\s*)(['\"]?)(?![A-Z_][A-Z0-9_]{1,63}(?:['\"]|\s|$))([^\s'\"]{8,})\3"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9._~+/=-]{6,})")
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{8,}"
    r"|(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}"
    r"|AIza[0-9A-Za-z_-]{12,}"
    r"|xox[baprs]-[A-Za-z0-9-]{8,}"
    r")\b"
)
_HELP_MODEL_FLAG_RE = re.compile(r"(?:^|[\s,])--model(?:\s|=|,|<|\[|$)", re.MULTILINE)
_HELP_EFFORT_FLAG_RE = re.compile(r"(?:^|[\s,])--effort(?:\s|=|,|<|\[|$)", re.MULTILINE)
_HELP_PATCH_FLAG_RE = re.compile(r"(?:^|[\s,])--patch(?:\s|=|,|<|\[|$)", re.MULTILINE)
_SAFE_PROBE_MARKER_RE = re.compile(
    r"(?:--help|\bargparse\b|\bcommander\b|\bclick\b|\btyper\b|\boptparse\b|\bgetopts\b|@deepseek-ai[\\/]dsh)",
    re.IGNORECASE,
)
_SCRIPT_REF_RE = re.compile(r"""["']?([A-Za-z0-9_.:@%~$\\/ -]+\.(?:py|js|mjs|cjs|ts|sh))["']?""", re.IGNORECASE)


def _has_control_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029):
            return True
    return False


def _is_symlink_or_junction(path: Path) -> bool:
    return bool(models._is_symlink_or_junction(path))


def _coerce_text(val: str | bytes | None) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return val


def _normalize_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    if not isinstance(mode, str):
        raise ValueError(f"Mode must be a string, got {type(mode).__name__}")
    cleaned = mode.strip()
    if cleaned.lower().startswith("mode:"):
        cleaned = cleaned[5:].strip()
    cleaned = cleaned.lower()
    if not cleaned:
        return None
    if cleaned not in VALID_EXECUTION_MODES:
        raise ValueError(f"Unknown mode {mode!r}; expected one of {VALID_EXECUTION_MODES}")
    return cleaned


def _collect_secret_values(
    runner_cfg: Mapping[str, Any] | None,
    env: Mapping[str, str],
) -> list[str]:
    if not runner_cfg:
        return []
    var_names: list[str] = []
    api_key_env = runner_cfg.get("api_key_env")
    if isinstance(api_key_env, str) and api_key_env:
        var_names.append(api_key_env)
    extra_vars = runner_cfg.get("extra_env_passthrough")
    if isinstance(extra_vars, list):
        for var in extra_vars:
            if isinstance(var, str) and var and var not in var_names:
                var_names.append(var)

    values: set[str] = set()
    for var in var_names:
        raw = env.get(var)
        if isinstance(raw, str) and raw:
            values.add(raw)
            stripped = raw.strip()
            if stripped:
                values.add(stripped)
    return sorted(values, key=len, reverse=True)


def _redact_text(text: str, secret_values: list[str]) -> str:
    if not text:
        return text
    out = text
    for secret in secret_values:
        if len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
        else:
            out = re.sub(
                rf"(?<![A-Za-z0-9_]){re.escape(secret)}(?![A-Za-z0-9_])",
                "[REDACTED]",
                out,
            )
    out = _BEARER_RE.sub(r"\1 [REDACTED]", out)
    out = _KNOWN_TOKEN_RE.sub("[REDACTED]", out)
    out = _ENV_ASSIGN_SECRET_RE.sub(r"\1\2\3[REDACTED]\3", out)
    return out


def _redact_list(items: list[str], secret_values: list[str]) -> list[str]:
    return [_redact_text(item, secret_values) for item in items]


def _bounded_tail(
    text: str,
    *,
    max_lines: int = DEFAULT_LOG_TAIL_LINES,
    max_chars: int = DEFAULT_LOG_TAIL_CHARS,
) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    tail = "\n".join(lines)
    if len(tail) > max_chars:
        tail = "...\n" + tail[-(max_chars - 4) :]
    return tail


def _command_display(argv: list[str], secret_values: list[str]) -> str:
    try:
        rendered = subprocess.list2cmdline(argv)
    except Exception:
        rendered = " ".join(argv)
    return _redact_text(rendered, secret_values)


def _make_payload(
    *,
    status: str,
    summary: str,
    evidence: list[str],
    unverified: list[str],
    changed_files: list[str],
    secret_values: list[str],
    runner: str | None = None,
    platform: str | None = None,
    role: str | None = None,
    handoff: str | None = None,
    reason: str | None = None,
    log_path: Path | None = None,
    exit_code: int | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": status,
        "summary": _redact_text(summary, secret_values),
        "evidence": _redact_list(evidence, secret_values),
        "unverified": _redact_list(unverified, secret_values),
        "changed_files": list(changed_files),
    }
    if runner is not None:
        payload["runner"] = runner
    if platform is not None:
        payload["platform"] = platform
    if role is not None:
        payload["role"] = role
    if handoff is not None:
        payload["handoff"] = handoff
    if reason is not None:
        payload["reason"] = _redact_text(reason, secret_values)
    if log_path is not None:
        payload["log_path"] = str(log_path)
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if warnings:
        payload["warnings"] = _redact_list(warnings, secret_values)
    return payload


def _is_cloud_reparse_stat(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0) or 0
    tag = getattr(st, "st_reparse_tag", 0) or 0
    if tag == _IO_REPARSE_TAG_ONEDRIVE:
        return True
    if (tag & _IO_REPARSE_TAG_CLOUD_MASK) == _IO_REPARSE_TAG_CLOUD_BASE:
        return True
    if (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) and (attrs & _CLOUD_REPARSE_ATTR_MASK):
        return True
    return False


def _is_onedrive_path(path: Path, env: Mapping[str, str]) -> bool:
    for part in path.parts:
        if part.lower().startswith("onedrive"):
            return True

    norm_target = os.path.normcase(str(path))
    for key, raw_val in env.items():
        if not key.lower().startswith("onedrive") or not isinstance(raw_val, str) or not raw_val.strip():
            continue
        try:
            od_root = Path(raw_val.strip()).expanduser().absolute()
        except OSError:
            continue
        norm_od = os.path.normcase(str(od_root)).rstrip("\\/")
        if norm_od and (norm_target == norm_od or norm_target.startswith(norm_od + os.sep)):
            return True
    return False


def _inspect_onedrive_and_cloud_reparse(
    cwd_abs: Path,
    env: Mapping[str, str],
) -> tuple[list[str], str | None]:
    """Detect OneDrive paths and Windows cloud reparse-point / `realpath` `EPERM` blocks."""
    warnings: list[str] = []
    remediation = (
        f"Workspace '{cwd_abs}' is inside a Windows OneDrive/cloud reparse path. "
        "Move the repository to a local non-OneDrive directory (e.g. C:\\Projects\\ or D:\\Projects\\) "
        "or pause OneDrive Files On-Demand to prevent realpath EPERM failures in dsh."
    )

    onedrive_hit = _is_onedrive_path(cwd_abs, env)
    if onedrive_hit:
        warnings.append(remediation)

    cloud_blocked = False
    block_detail: str | None = None

    components: list[Path] = [cwd_abs]
    for parent in cwd_abs.parents:
        if parent == parent.parent:
            break
        components.append(parent)

    for idx, comp in enumerate(components):
        try:
            st = os.lstat(comp)
        except OSError as exc:
            if idx == 0 and (
                isinstance(exc, PermissionError)
                or exc.errno in (errno.EPERM, errno.EACCES)
            ):
                cloud_blocked = True
                block_detail = f"os.lstat failed with {exc.strerror or exc}"
                break
            continue
        if _is_cloud_reparse_stat(st):
            cloud_blocked = True
            tag = getattr(st, "st_reparse_tag", 0) or 0
            block_detail = f"Windows cloud reparse point detected on '{comp}' (tag=0x{tag:08X})"
            break

    if not cloud_blocked:
        try:
            os.path.realpath(str(cwd_abs), strict=True)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if (
                isinstance(exc, PermissionError)
                or exc.errno in (errno.EPERM, errno.EACCES)
                or winerror in (5, 448, 1920)
            ):
                cloud_blocked = True
                block_detail = f"realpath EPERM/access error on '{cwd_abs}': {exc}"

    if cloud_blocked:
        if not onedrive_hit:
            warnings.append(
                f"Cloud reparse/realpath EPERM on '{cwd_abs}': {block_detail}. "
                "Move the repository to a local non-cloud directory before running external CLIs."
            )
        return warnings, f"Workspace blocked by cloud reparse/realpath EPERM ({block_detail}). {remediation}"

    return warnings, None


def _validate_cwd(raw_cwd: str | Path) -> tuple[Path, Path]:
    """Validate `cwd` exists, is a directory, is not a bare drive root, and has no symlink/junction escape."""
    if isinstance(raw_cwd, Path):
        raw_str = str(raw_cwd)
    elif isinstance(raw_cwd, str):
        raw_str = raw_cwd
    else:
        raise ValueError(f"cwd must be a string or Path, got {type(raw_cwd).__name__}")

    if not raw_str or not raw_str.strip() or _has_control_chars(raw_str):
        raise ValueError(f"Invalid cwd path: {raw_cwd!r}")
    if _DRIVE_ONLY_RE.fullmatch(raw_str.strip()):
        raise ValueError(f"Refusing bare drive/filesystem root as cwd: {raw_cwd!r}")

    cwd_path = Path(raw_str).expanduser()
    if _is_symlink_or_junction(cwd_path):
        raise ValueError(f"Refusing symlink or junction cwd: {cwd_path}")

    cwd_abs = cwd_path.absolute()
    if cwd_abs == cwd_abs.parent or len(cwd_abs.parts) <= 1:
        raise ValueError(f"Refusing bare drive/filesystem root as cwd: {cwd_abs}")
    if _is_symlink_or_junction(cwd_abs):
        raise ValueError(f"Refusing symlink or junction cwd: {cwd_abs}")

    if not cwd_path.exists():
        raise FileNotFoundError(f"Working directory does not exist: {cwd_path}")
    if not cwd_path.is_dir():
        raise ValueError(f"Working directory is not a directory: {cwd_path}")

    if _is_symlink_or_junction(cwd_abs / ".git"):
        raise ValueError(f"Refusing symlink or junction '.git' entry in cwd: {cwd_abs / '.git'}")

    cur = cwd_abs
    while cur != cur.parent:
        # On POSIX, depth-1 roots like /tmp or /var can be OS-managed symlinks (/var -> /private/var).
        if os.name == "nt" or len(cur.parts) > 2:
            if _is_symlink_or_junction(cur):
                raise ValueError(f"Refusing symlink or junction path component in cwd: {cur}")
        cur = cur.parent

    resolved_cwd = cwd_path.resolve()
    if resolved_cwd == resolved_cwd.parent or len(resolved_cwd.parts) <= 1:
        raise ValueError(f"Refusing bare drive/filesystem root as resolved cwd: {resolved_cwd}")
    return cwd_abs, resolved_cwd


def _validate_plan_path(
    raw_plan_path: str | Path,
    cwd_abs: Path,
    resolved_cwd: Path,
) -> Path:
    """Validate `plan_path` stays inside `cwd`, exists, has no symlink/junction escape, and has Agent:/Files:."""
    if isinstance(raw_plan_path, Path):
        plan_str = str(raw_plan_path)
    elif isinstance(raw_plan_path, str):
        plan_str = raw_plan_path
    else:
        raise ValueError(f"plan_path must be a string or Path, got {type(raw_plan_path).__name__}")

    if not plan_str or not plan_str.strip() or _has_control_chars(plan_str):
        raise ValueError(f"Invalid plan_path: {raw_plan_path!r}")

    plan_input = Path(plan_str).expanduser()
    candidate = plan_input if plan_input.is_absolute() else (cwd_abs / plan_input)

    # Check intermediate components inside cwd before resolving.
    base_for_walk = cwd_abs
    try:
        rel = candidate.relative_to(cwd_abs)
    except ValueError:
        try:
            rel = candidate.relative_to(resolved_cwd)
            base_for_walk = resolved_cwd
        except ValueError as exc:
            raise ValueError(
                f"plan_path '{raw_plan_path}' escapes working directory '{cwd_abs}'"
            ) from exc

    walk = base_for_walk
    for part in rel.parts:
        if part == "..":
            raise ValueError(f"Path traversal '..' rejected in plan_path: {raw_plan_path!r}")
        walk = walk / part
        if _is_symlink_or_junction(walk):
            raise ValueError(f"Refusing symlink or junction path component in plan_path: {walk}")

    resolved_plan = candidate.resolve()
    if not resolved_plan.is_relative_to(resolved_cwd):
        raise ValueError(
            f"Resolved plan_path '{resolved_plan}' escapes working directory '{resolved_cwd}'"
        )
    if not resolved_plan.is_file():
        raise FileNotFoundError(f"Plan file not found: {resolved_plan}")

    text = resolved_plan.read_text(encoding="utf-8-sig", errors="replace")
    if "Agent:" not in text or "Files:" not in text:
        raise ValueError(
            f"Plan '{resolved_plan.name}' must declare 'Agent:' and 'Files:' headers"
        )
    return resolved_plan


def _resolve_binary_executable(binary: str, env: Mapping[str, str]) -> str | None:
    models.validate_runner_binary(binary)
    path_env = env.get("PATH")
    found = shutil.which(binary, path=path_env)
    if found is not None:
        cand = Path(found)
        if cand.is_file():
            return str(cand)
    p = Path(binary)
    if p.is_absolute() and p.is_file():
        return str(p)
    return None


def _run_preflight(
    runner_cfg: Mapping[str, Any],
    env: Mapping[str, str],
) -> tuple[str | None, list[str]]:
    """Validate executable resolution and required environment variables."""
    errors: list[str] = []
    raw_binary = str(runner_cfg.get("binary") or models.DEFAULT_RUNNER_BINARY)
    resolved_binary: str | None = None
    try:
        resolved_binary = _resolve_binary_executable(raw_binary, env)
        if resolved_binary is None:
            errors.append(f"Runner binary {raw_binary!r} not found on PATH or not executable")
    except ValueError as exc:
        errors.append(str(exc))

    required_vars: list[str] = []
    api_key_env = runner_cfg.get("api_key_env")
    if isinstance(api_key_env, str) and api_key_env:
        required_vars.append(api_key_env)
    extra_vars = runner_cfg.get("extra_env_passthrough")
    if isinstance(extra_vars, list):
        for item in extra_vars:
            if isinstance(item, str) and item and item not in required_vars:
                required_vars.append(item)

    missing_vars: list[str] = []
    for var in required_vars:
        try:
            models.validate_env_var_name(var)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        val = env.get(var)
        if not isinstance(val, str) or not val.strip():
            missing_vars.append(var)

    if missing_vars:
        errors.append(
            "Missing or empty required environment variable(s): " + ", ".join(missing_vars)
        )

    return resolved_binary, errors


def _run_git(
    cwd: Path,
    args: list[str],
    *,
    text: bool = True,
    timeout: int = GIT_CMD_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[Any]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": timeout,
        "shell": False,
    }
    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    return subprocess.run(["git", "-C", str(cwd), *args], **kwargs)


def _file_fingerprint(path: Path) -> tuple[str, int, int, str]:
    try:
        if _is_symlink_or_junction(path):
            st = os.lstat(path)
            target = os.readlink(path) if path.is_symlink() else "<junction>"
            return ("symlink", 0, st.st_mtime_ns, target)
        if not path.exists():
            return ("missing", 0, 0, "")
        if path.is_dir():
            st = path.stat()
            return ("dir", 0, st.st_mtime_ns, "")
        st = path.stat()
        digest = hashlib.sha256()
        if st.st_size <= 20 * 1024 * 1024:
            with path.open("rb") as handle:
                while chunk := handle.read(65536):
                    digest.update(chunk)
            return ("file", st.st_size, st.st_mtime_ns, digest.hexdigest())
        return ("large_file", st.st_size, st.st_mtime_ns, "")
    except OSError:
        return ("error", 0, 0, "")


def _parse_porcelain_z(raw: bytes) -> dict[str, str]:
    entries: dict[str, str] = {}
    tokens = raw.split(b"\0")
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        decoded = tok.decode("utf-8", errors="replace")
        if len(decoded) < 4:
            continue
        xy = decoded[:2]
        rel_path = decoded[3:].replace("\\", "/")
        entries[rel_path] = xy
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx < len(tokens):
                orig = tokens[idx].decode("utf-8", errors="replace").replace("\\", "/")
                idx += 1
                if orig and orig not in entries:
                    entries[orig] = f"{xy}:orig"
    return entries


def _snapshot_git_state(cwd: Path) -> dict[str, Any]:
    """Capture pre-run git worktree status and per-file metadata/digest."""
    try:
        inside = _run_git(cwd, ["rev-parse", "--is-inside-work-tree"])
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return {"is_git": False}

        top_proc = _run_git(cwd, ["rev-parse", "--show-toplevel"])
        git_root = Path(top_proc.stdout.strip()).resolve() if top_proc.returncode == 0 and top_proc.stdout.strip() else cwd

        head_proc = _run_git(cwd, ["rev-parse", "HEAD"])
        head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None

        status_proc = _run_git(cwd, ["status", "--porcelain=v1", "-uall", "-z"], text=False)
        status_map = _parse_porcelain_z(status_proc.stdout) if status_proc.returncode == 0 else {}
        fingerprints = {
            rel: _file_fingerprint(git_root / rel)
            for rel in status_map
        }
        return {
            "is_git": True,
            "git_root": git_root,
            "head_sha": head_sha,
            "status_map": status_map,
            "fingerprints": fingerprints,
        }
    except (OSError, subprocess.SubprocessError):
        return {"is_git": False}


def _capture_git_changes(cwd: Path, pre_snapshot: dict[str, Any]) -> tuple[list[str], str, list[str]]:
    """Compare post-run git status against `pre_snapshot` and capture `git diff --stat`."""
    if not pre_snapshot.get("is_git"):
        return [], "", ["Git repository not detected; changed_files tracking skipped."]

    git_root: Path = pre_snapshot["git_root"]
    pre_head: str | None = pre_snapshot.get("head_sha")
    pre_status: dict[str, str] = pre_snapshot.get("status_map", {})
    pre_fps: dict[str, tuple[str, int, int, str]] = pre_snapshot.get("fingerprints", {})

    notes: list[str] = []
    changed: set[str] = set()

    try:
        post_head_proc = _run_git(cwd, ["rev-parse", "HEAD"])
        post_head = post_head_proc.stdout.strip() if post_head_proc.returncode == 0 else None

        post_status_proc = _run_git(cwd, ["status", "--porcelain=v1", "-uall", "-z"], text=False)
        post_status = _parse_porcelain_z(post_status_proc.stdout) if post_status_proc.returncode == 0 else {}

        for rel, xy in post_status.items():
            if rel not in pre_status:
                changed.add(rel)
                continue
            if xy != pre_status[rel] or _file_fingerprint(git_root / rel) != pre_fps.get(rel):
                changed.add(rel)

        for rel in pre_status:
            if rel not in post_status:
                if _file_fingerprint(git_root / rel) != pre_fps.get(rel):
                    changed.add(rel)

        if pre_head and post_head and pre_head != post_head:
            diff_names = _run_git(cwd, ["diff", "--name-only", pre_head, post_head])
            if diff_names.returncode == 0:
                for line in diff_names.stdout.splitlines():
                    clean_line = line.strip().replace("\\", "/")
                    if clean_line:
                        changed.add(clean_line)

        stat_parts: list[str] = []
        changed_sorted = sorted(changed)
        if changed_sorted:
            path_filter = ["--", *changed_sorted] if len(changed_sorted) <= 200 else []
            diff_stat = _run_git(cwd, ["diff", "--stat", *path_filter])
            if diff_stat.returncode == 0 and diff_stat.stdout.strip():
                stat_parts.append(diff_stat.stdout.strip())
            cached_stat = _run_git(cwd, ["diff", "--cached", "--stat", *path_filter])
            if cached_stat.returncode == 0 and cached_stat.stdout.strip():
                stat_parts.append("staged:\n" + cached_stat.stdout.strip())
            if pre_head and post_head and pre_head != post_head:
                commit_stat = _run_git(cwd, ["diff", "--stat", pre_head, post_head, *path_filter])
                if commit_stat.returncode == 0 and commit_stat.stdout.strip():
                    stat_parts.append("committed:\n" + commit_stat.stdout.strip())
        return changed_sorted, "\n".join(stat_parts), notes
    except (OSError, subprocess.SubprocessError) as exc:
        notes.append(f"Post-run git diff capture failed: {exc}")
        return sorted(changed), "", notes


def _write_runner_log(
    *,
    role: str,
    home: str | Path | None,
    command_display: str,
    cwd: Path,
    exit_code: int | None,
    timed_out: bool,
    stdout_text: str,
    stderr_text: str,
    warnings: list[str],
    notes: list[str],
    secret_values: list[str],
) -> Path:
    paddock_root = models._resolve_paddock_home(home)
    logs_dir = paddock_root / "logs"
    runners_dir = logs_dir / "runners"
    for comp in (logs_dir, runners_dir):
        if _is_symlink_or_junction(comp):
            raise ValueError(f"Refusing symlink or junction runner log directory: {comp}")
    runners_dir.mkdir(parents=True, exist_ok=True)
    resolved_runners = runners_dir.resolve()
    if resolved_runners.parent.parent != paddock_root or resolved_runners.name != "runners":
        raise ValueError(f"Runner log directory escapes Paddock home: {resolved_runners}")

    safe_role = re.sub(r"[^a-z0-9._-]", "-", role.lower()) or "worker"
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond:06d}Z"
    log_path = resolved_runners / f"{stamp}-{safe_role}.log"
    if _is_symlink_or_junction(log_path):
        raise ValueError(f"Refusing symlink or junction runner log file: {log_path}")

    sections = [
        f"timestamp: {now.isoformat()}",
        f"role: {safe_role}",
        f"cwd: {cwd}",
        f"command: {command_display}",
        f"timed_out: {timed_out}",
        f"exit_code: {exit_code}",
    ]
    if warnings:
        sections.append("warnings:\n" + "\n".join(f"- {w}" for w in warnings))
    if notes:
        sections.append("notes:\n" + "\n".join(f"- {n}" for n in notes))
    sections.append("--- STDOUT ---\n" + stdout_text)
    sections.append("--- STDERR ---\n" + stderr_text)

    redacted = _redact_text("\n\n".join(sections) + "\n", secret_values)
    memory.atomic_write_text(log_path, redacted)
    return log_path


@dataclass
class AdapterInvocation:
    """Prepared external CLI command, stdin payload, env updates, and temp files to clean up."""

    argv: list[str]
    stdin_text: str = ""
    env_overrides: dict[str, str] = field(default_factory=dict)
    cleanup_paths: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    prompt_transport: str = "argv"
    prompt_file: Path | None = None


class RunnerAdapter:
    """Extensible interface for external headless CLI runner adapters."""

    name: str = ""

    def build_invocation(
        self,
        *,
        binary: str,
        profile: str,
        model: str | None,
        effort: str | None,
        prompt: str,
        cwd: Path,
        env: Mapping[str, str],
        resolved_binary: str | None = None,
    ) -> AdapterInvocation:
        raise NotImplementedError


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_double and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.rstrip()


def _unquote_yaml_token(raw: str) -> str:
    val = _strip_yaml_comment(raw).strip()
    if len(val) >= 2 and ((val[0] == "'" and val[-1] == "'") or (val[0] == '"' and val[-1] == '"')):
        return val[1:-1]
    return val


def _parse_dsh_patch_file(path: Path) -> dict[str, Any]:
    """Extract `agent-default-model` and `llm-pi-ai` provider/model hints from `cordis.patch.yml`."""
    info: dict[str, Any] = {
        "default_provider": None,
        "default_model": None,
        "default_effort": None,
        "providers": {},
    }
    try:
        if _is_symlink_or_junction(path) or not path.is_file():
            return info
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return info

    current_id: str | None = None
    in_config = False
    config_indent = 0
    in_providers = False
    providers_indent = 0
    current_provider: str | None = None
    provider_indent = 0
    in_models = False
    models_indent = 0
    current_model: str | None = None
    in_efforts = False
    efforts_indent = 0

    for raw_line in lines:
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if stripped.startswith("- ") and indent == 0:
            item_rest = stripped[2:].strip()
            in_config = False
            in_providers = False
            in_models = False
            in_efforts = False
            current_provider = None
            current_model = None
            if item_rest.startswith("id:"):
                current_id = _unquote_yaml_token(item_rest.split(":", 1)[1])
            else:
                current_id = None
            continue

        if current_id is None:
            if stripped.startswith("id:"):
                current_id = _unquote_yaml_token(stripped.split(":", 1)[1])
            continue

        if not in_config:
            if stripped == "config:":
                in_config = True
                config_indent = indent
            continue

        if indent <= config_indent:
            in_config = False
            in_providers = False
            in_models = False
            in_efforts = False
            continue

        if current_id == "agent-default-model" and ":" in stripped:
            k, v = stripped.split(":", 1)
            val = _unquote_yaml_token(v)
            if k.strip() == "provider" and val:
                info["default_provider"] = val
            elif k.strip() == "model" and val:
                info["default_model"] = val
            elif k.strip() == "reasoningEffort" and val:
                info["default_effort"] = val
            continue

        if current_id == "llm-pi-ai":
            if not in_providers:
                if stripped == "providers:":
                    in_providers = True
                    providers_indent = indent
                continue
            if indent <= providers_indent:
                in_providers = False
                in_models = False
                in_efforts = False
                current_provider = None
                continue
            if current_provider is None or indent <= provider_indent:
                if stripped.endswith(":") and not stripped.startswith("- "):
                    current_provider = _unquote_yaml_token(stripped[:-1])
                    provider_indent = indent
                    info["providers"].setdefault(current_provider, {})
                    in_models = False
                    in_efforts = False
                continue
            if not in_models:
                if stripped in ("models:", "modelOverrides:"):
                    in_models = True
                    models_indent = indent
                    in_efforts = False
                continue
            if indent <= models_indent:
                in_models = False
                in_efforts = False
                current_model = None
                continue
            if stripped.startswith("- id:"):
                current_model = _unquote_yaml_token(stripped.split(":", 1)[1])
                info["providers"][current_provider].setdefault(current_model, set())
                in_efforts = False
                continue
            if stripped.endswith(":") and not stripped.startswith("- ") and not in_efforts:
                key_name = _unquote_yaml_token(stripped[:-1])
                if key_name == "reasoningEfforts" and current_model:
                    in_efforts = True
                    efforts_indent = indent
                elif key_name not in ("input", "compat", "reasoningEfforts") and indent <= models_indent + 4:
                    current_model = key_name
                    info["providers"][current_provider].setdefault(current_model, set())
                continue
            if in_efforts:
                if indent <= efforts_indent:
                    in_efforts = False
                elif ":" in stripped and current_model:
                    eff_key = _unquote_yaml_token(stripped.split(":", 1)[0])
                    if eff_key:
                        info["providers"][current_provider][current_model].add(eff_key)

    return info


def _load_dsh_profile_hints(profile: str, env: Mapping[str, str]) -> dict[str, Any]:
    raw_home = env.get("DSH_HOME", "").strip()
    dsh_home = Path(raw_home).expanduser() if raw_home else (Path.home() / ".dsh")
    merged: dict[str, Any] = {
        "default_provider": None,
        "default_model": None,
        "default_effort": None,
        "providers": {},
    }
    for patch_path in (
        dsh_home / "profiles" / profile / "cordis.patch.yml",
        dsh_home / "cordis.patch.yml",
    ):
        parsed = _parse_dsh_patch_file(patch_path)
        if parsed["default_provider"]:
            merged["default_provider"] = parsed["default_provider"]
        if parsed["default_model"]:
            merged["default_model"] = parsed["default_model"]
        if parsed["default_effort"]:
            merged["default_effort"] = parsed["default_effort"]
        for prov, model_map in parsed["providers"].items():
            target_prov = merged["providers"].setdefault(prov, {})
            for m_id, eff_set in model_map.items():
                target_prov.setdefault(m_id, set()).update(eff_set)
    return merged


def _script_supports_help_probe(resolved_binary: str) -> bool:
    """Return True if `resolved_binary` is safe to probe with `--help` without running side effects."""
    if getattr(subprocess.run, "__module__", "") != "subprocess":
        return True
    bin_path = Path(resolved_binary)
    try:
        raw = bin_path.read_bytes()[:65536]
    except OSError:
        return False
    if b"\x00" in raw:
        return True
    text = raw.decode("utf-8", errors="replace")
    if _SAFE_PROBE_MARKER_RE.search(text):
        return True
    for match in _SCRIPT_REF_RE.finditer(text):
        ref = match.group(1)
        if ref.lower().endswith(".exe"):
            continue
        expanded = ref.replace("%~dp0", str(bin_path.parent) + os.sep).replace("%dp0%", str(bin_path.parent))
        cand = Path(expanded)
        if not cand.is_absolute():
            cand = bin_path.parent / cand
        if cand.is_file():
            try:
                sub_text = cand.read_text(encoding="utf-8-sig", errors="replace")[:65536]
                if _SAFE_PROBE_MARKER_RE.search(sub_text):
                    return True
            except OSError:
                pass
    return False


_PROBE_CACHE: dict[tuple[str, str, int, int], dict[str, Any]] = {}


def _probe_dsh_cli_flags(
    resolved_binary: str,
    profile: str,
    cwd: Path,
    env: Mapping[str, str],
    *,
    check_patch: bool = False,
) -> dict[str, bool]:
    """Probe `dsh` launcher and profile help text to verify supported CLI options."""
    caps = {
        "probed": False,
        "supports_model": False,
        "supports_effort": False,
        "supports_patch": False,
    }
    if not _script_supports_help_probe(resolved_binary):
        return caps

    use_cache = getattr(subprocess.run, "__module__", "") == "subprocess"
    cache_key: tuple[str, str, int, int] | None = None
    if use_cache:
        try:
            st = Path(resolved_binary).stat()
            cache_key = (resolved_binary, profile, st.st_mtime_ns, st.st_size)
        except OSError:
            cache_key = None

    cached = _PROBE_CACHE.get(cache_key) if cache_key is not None else None
    if cached is not None:
        caps["probed"] = True
        caps["supports_model"] = bool(cached["supports_model"])
        caps["supports_effort"] = bool(cached["supports_effort"])
        if not check_patch or cached["supports_patch"] is not None:
            caps["supports_patch"] = bool(cached["supports_patch"])
            return caps
    else:
        caps["probed"] = True
        try:
            prof_proc = subprocess.run(
                [resolved_binary, "--profile", profile, "--help"],
                cwd=str(cwd),
                env=dict(env),
                input="",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PROBE_TIMEOUT_SECONDS,
                shell=False,
            )
            prof_text = f"{prof_proc.stdout}\n{prof_proc.stderr}"
            if prof_proc.returncode == 0:
                caps["supports_model"] = bool(_HELP_MODEL_FLAG_RE.search(prof_text))
                caps["supports_effort"] = bool(_HELP_EFFORT_FLAG_RE.search(prof_text))
        except (OSError, subprocess.SubprocessError):
            pass

    patch_val: bool | None = cached["supports_patch"] if cached is not None else None
    if check_patch and patch_val is None:
        patch_val = False
        try:
            root_proc = subprocess.run(
                [resolved_binary, "--help"],
                cwd=str(cwd),
                env=dict(env),
                input="",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=PROBE_TIMEOUT_SECONDS,
                shell=False,
            )
            root_text = f"{root_proc.stdout}\n{root_proc.stderr}"
            if root_proc.returncode == 0:
                patch_val = bool(_HELP_PATCH_FLAG_RE.search(root_text))
        except (OSError, subprocess.SubprocessError):
            pass

    caps["supports_patch"] = bool(patch_val)
    if cache_key is not None:
        _PROBE_CACHE[cache_key] = {
            "supports_model": caps["supports_model"],
            "supports_effort": caps["supports_effort"],
            "supports_patch": patch_val,
        }

    return caps


def _build_cordis_patch_overlay(
    *,
    hints: dict[str, Any],
    model: str | None,
    effort: str | None,
) -> tuple[Path | None, str | None]:
    """Create a temporary `cordis.patch.yml` overlay when `model` resolves cleanly in profile hints."""
    if model is None and effort is None:
        return None, None

    providers: dict[str, dict[str, set[str]]] = hints.get("providers", {})
    default_provider: str | None = hints.get("default_provider")
    default_model: str | None = hints.get("default_model")
    default_effort: str | None = hints.get("default_effort")

    resolved_provider: str | None = None
    resolved_model: str | None = model
    supported_efforts: set[str] | None = None

    if resolved_model is not None:
        for prov, model_map in providers.items():
            if resolved_model in model_map:
                resolved_provider = prov
                supported_efforts = model_map[resolved_model]
                break
        if resolved_provider is None and default_provider and default_model == resolved_model:
            resolved_provider = default_provider
            supported_efforts = providers.get(default_provider, {}).get(resolved_model)
        if resolved_provider is None and resolved_model.startswith("deepseek-"):
            resolved_provider = default_provider or "deepseek-official"
            supported_efforts = {"off", "low", "high", "max"}
    else:
        resolved_provider = default_provider
        resolved_model = default_model
        if resolved_provider and resolved_model:
            supported_efforts = providers.get(resolved_provider, {}).get(resolved_model)

    if not resolved_provider or not resolved_model:
        return None, (
            f"Model {model!r} was not found in dsh cordis.patch.yml; "
            "omitting unsupported CLI/patch model override and using profile default."
        )

    resolved_effort: str | None = None
    note: str | None = None
    if effort is not None:
        if supported_efforts and effort in supported_efforts:
            resolved_effort = effort
        elif resolved_provider in ("deepseek-official", "deepseek-account") and effort in (
            "off",
            "low",
            "high",
            "max",
        ):
            resolved_effort = effort
        else:
            note = (
                f"Effort {effort!r} is not declared in dsh cordis.patch.yml for {resolved_model!r}; "
                "omitting reasoningEffort to prevent UNSUPPORTED_REASONING_EFFORT."
            )

    if (
        resolved_provider == default_provider
        and resolved_model == default_model
        and resolved_effort == default_effort
    ):
        return None, note

    lines = [
        "- id: agent-default-model",
        "  config:",
        f"    provider: {json.dumps(resolved_provider)}",
        f"    model: {json.dumps(resolved_model)}",
    ]
    if resolved_effort is not None:
        lines.append(f"    reasoningEffort: {json.dumps(resolved_effort)}")
    patch_content = "\n".join(lines) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix="paddock-dsh-patch-", suffix=".yml")
    patch_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(patch_content)
    except BaseException:
        try:
            patch_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return patch_path, note


class DshAdapter(RunnerAdapter):
    """Adapter for `@deepseek-ai/dsh` headless CLI execution."""

    name = "dsh"

    def build_invocation(
        self,
        *,
        binary: str,
        profile: str,
        model: str | None,
        effort: str | None,
        prompt: str,
        cwd: Path,
        env: Mapping[str, str],
        resolved_binary: str | None = None,
    ) -> AdapterInvocation:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("Prompt must be a non-empty string")
        clean_profile = models.validate_runner_profile(profile or models.DEFAULT_RUNNER_PROFILE)
        clean_model: str | None = None
        clean_effort: str | None = None
        if model is not None:
            clean_model, clean_effort = models.validate_external_model_id(model, effort)
        elif effort is not None:
            clean_effort = models.validate_effort(effort)

        exe = resolved_binary or _resolve_binary_executable(binary, env)
        if exe is None:
            raise FileNotFoundError(f"Runner binary {binary!r} not found on PATH or not executable")

        launcher_flags: list[str] = ["--profile", clean_profile]
        app_flags: list[str] = []
        cleanup_paths: list[Path] = []
        notes: list[str] = []

        if clean_model is not None or clean_effort is not None:
            hints = _load_dsh_profile_hints(clean_profile, env)
            has_patch_hints = bool(hints.get("providers") or hints.get("default_provider"))
            caps = _probe_dsh_cli_flags(
                exe,
                clean_profile,
                cwd,
                env,
                check_patch=has_patch_hints,
            )
            applied_via_flags = False
            if clean_model is not None and caps["supports_model"]:
                app_flags.extend(["--model", clean_model])
                applied_via_flags = True
            if clean_effort is not None and caps["supports_effort"]:
                app_flags.extend(["--effort", clean_effort])
                applied_via_flags = True

            need_patch_model = clean_model if (clean_model is not None and not caps["supports_model"]) else None
            need_patch_effort = clean_effort if (clean_effort is not None and not caps["supports_effort"]) else None
            if (need_patch_model is not None or need_patch_effort is not None) and caps["supports_patch"]:
                patch_path, patch_note = _build_cordis_patch_overlay(
                    hints=hints,
                    model=need_patch_model or clean_model,
                    effort=need_patch_effort,
                )
                if patch_note:
                    notes.append(patch_note)
                if patch_path is not None:
                    cleanup_paths.append(patch_path)
                    launcher_flags.extend(["--patch", str(patch_path)])
            elif (need_patch_model is not None or need_patch_effort is not None) and not applied_via_flags:
                notes.append(
                    "dsh profile CLI flags (--model/--effort) were not advertised; "
                    "omitting unverified flags to preserve CLI compatibility."
                )

        base_argv = [exe, *launcher_flags, *app_flags]
        pos_argv = [*base_argv, "--", prompt] if prompt.startswith("-") else [*base_argv, prompt]
        try:
            cmd_len = len(subprocess.list2cmdline(pos_argv))
        except Exception:
            cmd_len = sum(len(part) + 3 for part in pos_argv)

        is_win_batch = os.name == "nt" and exe.lower().endswith((".cmd", ".bat"))
        has_newline = "\n" in prompt or "\r" in prompt
        needs_stdin_fallback = (
            len(prompt) > MAX_POSITIONAL_PROMPT_CHARS
            or cmd_len > MAX_COMMAND_LINE_CHARS
            or (is_win_batch and has_newline)
        )

        if not needs_stdin_fallback:
            return AdapterInvocation(
                argv=pos_argv,
                stdin_text="",
                cleanup_paths=cleanup_paths,
                notes=notes,
                prompt_transport="argv",
            )

        fd, tmp_prompt_name = tempfile.mkstemp(
            prefix="paddock-dsh-prompt-",
            suffix=".txt",
        )
        prompt_file_path = Path(tmp_prompt_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(prompt)
        except BaseException:
            try:
                prompt_file_path.unlink(missing_ok=True)
            except OSError:
                pass
            for extra in cleanup_paths:
                try:
                    extra.unlink(missing_ok=True)
                except OSError:
                    pass
            raise

        cleanup_paths.append(prompt_file_path)
        reason_detail = (
            "Windows .cmd/.bat shim multiline safety"
            if is_win_batch and has_newline and len(prompt) <= MAX_POSITIONAL_PROMPT_CHARS and cmd_len <= MAX_COMMAND_LINE_CHARS
            else f"prompt/command length ({len(prompt)} prompt chars, {cmd_len} cmd chars) exceeded safe Windows CreateProcess threshold"
        )
        notes.append(f"Prompt routed via stdin and temp UTF-8 file ({reason_detail}).")

        return AdapterInvocation(
            argv=[*base_argv, "-"],
            stdin_text=prompt,
            cleanup_paths=cleanup_paths,
            notes=notes,
            prompt_transport="stdin",
            prompt_file=prompt_file_path,
        )


ADAPTER_REGISTRY: dict[str, RunnerAdapter] = {
    "dsh": DshAdapter(),
}


def _cleanup_paths(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _resolve_execution_spec(
    *,
    platform: str,
    role: str,
    cwd: str | Path,
    runner_name: str | None,
    runner_config: dict[str, Any] | None,
    model: str | None,
    effort: str | None,
    home: str | Path | None,
) -> tuple[str, dict[str, Any] | None, str | None, str | None, str | None]:
    """Resolve `(runner_name, runner_config, model, effort, block_reason)` for `(platform, role)`."""
    if runner_config is not None:
        effective_name = runner_name or str(runner_config.get("name") or "explicit")
        raw_cfg = {k: v for k, v in runner_config.items() if k != "name"}
        adapter_val = raw_cfg.get("adapter")
        if not isinstance(adapter_val, str) or adapter_val not in ADAPTER_REGISTRY:
            return effective_name, None, model, effort, (
                f"Unregistered or unsupported runner adapter {adapter_val!r} for runner {effective_name!r}"
            )
        try:
            clean_cfg = models._validate_runner_entry(effective_name, raw_cfg)
        except ValueError as exc:
            return effective_name, None, model, effort, str(exc)
        return effective_name, clean_cfg, model, effort, None

    if runner_name is not None:
        if runner_name == "native":
            return "native", None, model, effort, None
        clean_name = models.validate_runner_name(runner_name)
        runners = models.resolve_runners(cwd, home=home)
        if clean_name not in runners:
            return clean_name, None, model, effort, (
                f"Unknown runner {clean_name!r}; register it first with runner-add"
            )
        cfg = runners[clean_name]
        eff_model = model
        eff_effort = effort
        if eff_model is None or eff_effort is None:
            role_res = models.resolve_role(platform, role, cwd, home=home)
            if role_res.get("runner") == clean_name:
                if eff_model is None:
                    eff_model = role_res.get("model")
                if eff_effort is None:
                    eff_effort = role_res.get("effort")
        return clean_name, cfg, eff_model, eff_effort, None

    role_res = models.resolve_role(
        platform,
        role,
        cwd,
        call_time_model=model,
        call_time_effort=effort,
        home=home,
    )
    active_runner = str(role_res.get("runner") or "native")
    if active_runner == "native":
        return "native", None, role_res.get("model"), role_res.get("effort"), None
    cfg = role_res.get("runner_config")
    if not isinstance(cfg, dict):
        return active_runner, None, role_res.get("model"), role_res.get("effort"), (
            f"Runner {active_runner!r} bound to {platform}.{role} is not defined in effective runners"
        )
    return active_runner, cfg, role_res.get("model"), role_res.get("effort"), None


def execute_task(
    platform: str = "antigravity",
    role: str = "implementer",
    cwd: str | Path = ".",
    *,
    prompt: str | None = None,
    prompt_file: str | Path | None = None,
    plan_path: str | Path | None = None,
    mode: str | None = None,
    runner: str | None = None,
    runner_name: str | None = None,
    runner_config: dict[str, Any] | None = None,
    model: str | None = None,
    effort: str | None = None,
    home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate environment/worktree, execute external CLI adapter, and return `WORKER_SCHEMA` JSON."""
    clean_platform = models.validate_platform(platform)
    clean_role = models.validate_role(role)
    clean_mode = _normalize_mode(mode)
    if runner is not None and runner_name is not None and runner != runner_name:
        raise ValueError("Conflicting 'runner' and 'runner_name' arguments")
    selected_runner = runner if runner is not None else runner_name

    env_map = dict(os.environ) if env is None else dict(env)
    secret_values: list[str] = []

    # Resolve prompt text early if provided, without failing Mode: git handoff.
    if prompt is not None and prompt_file is not None:
        raise ValueError("Specify either 'prompt' or 'prompt_file', not both")
    effective_prompt = prompt
    if prompt_file is not None:
        pf = Path(prompt_file).expanduser()
        if _is_symlink_or_junction(pf):
            return _make_payload(
                status="BLOCKED: env",
                summary=f"Refusing symlink or junction prompt file: {pf}",
                evidence=[f"prompt_file={pf}"],
                unverified=["External CLI was not executed."],
                changed_files=[],
                secret_values=secret_values,
                runner=selected_runner,
                platform=clean_platform,
                role=clean_role,
            )
        if not pf.is_file():
            return _make_payload(
                status="BLOCKED: env",
                summary=f"Prompt file not found: {pf}",
                evidence=[f"prompt_file={pf}"],
                unverified=["External CLI was not executed."],
                changed_files=[],
                secret_values=secret_values,
                runner=selected_runner,
                platform=clean_platform,
                role=clean_role,
            )
        effective_prompt = pf.read_text(encoding="utf-8", errors="replace")

    # Guard cwd safely before config resolution if cwd is a symlink/root/non-existent,
    # except still respect Mode: git isolation first when runner_config is resolved safely.
    cwd_for_lookup: str | Path = cwd
    try:
        raw_cwd_probe = Path(str(cwd)).expanduser()
        if _DRIVE_ONLY_RE.fullmatch(str(cwd).strip()) or _is_symlink_or_junction(raw_cwd_probe):
            cwd_for_lookup = "."
    except Exception:
        cwd_for_lookup = "."

    # Step 1: Resolve runner config and adapter registry.
    try:
        eff_runner, eff_cfg, eff_model, eff_effort, spec_err = _resolve_execution_spec(
            platform=clean_platform,
            role=clean_role,
            cwd=cwd_for_lookup,
            runner_name=selected_runner,
            runner_config=runner_config,
            model=model,
            effort=effort,
            home=home,
        )
    except ValueError as exc:
        return _make_payload(
            status="BLOCKED: env",
            summary=f"Runner configuration resolution failed: {exc}",
            evidence=[f"platform={clean_platform}", f"role={clean_role}"],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=selected_runner,
            platform=clean_platform,
            role=clean_role,
        )

    secret_values = _collect_secret_values(eff_cfg, env_map)

    if eff_runner == "native":
        return _make_payload(
            status="FALLBACK_NATIVE",
            handoff="native",
            reason="native_runner_configured",
            summary=f"Role {clean_platform}.{clean_role} is configured for native execution.",
            evidence=[f"platform={clean_platform}", f"role={clean_role}", "runner=native", "handoff=native"],
            unverified=["No external CLI execution occurred; awaiting native host subagent."],
            changed_files=[],
            secret_values=secret_values,
            runner="native",
            platform=clean_platform,
            role=clean_role,
        )

    if spec_err is not None or eff_cfg is None:
        return _make_payload(
            status="BLOCKED: env",
            summary=spec_err or f"Missing runner configuration for {eff_runner!r}",
            evidence=[f"platform={clean_platform}", f"role={clean_role}", f"runner={eff_runner}"],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
        )

    adapter_name = str(eff_cfg.get("adapter") or "")
    adapter = ADAPTER_REGISTRY.get(adapter_name)
    if adapter is None:
        return _make_payload(
            status="BLOCKED: env",
            summary=f"Unregistered runner adapter {adapter_name!r} for runner {eff_runner!r}",
            evidence=[f"runner={eff_runner}", f"adapter={adapter_name}"],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
        )

    # Step 2: Enforce Mode: git isolation.
    allow_git_mode = bool(eff_cfg.get("allow_git_mode", False))
    if clean_mode == "git" and not allow_git_mode:
        return _make_payload(
            status="FALLBACK_NATIVE",
            handoff="native",
            reason="mode_git_isolated",
            summary=(
                f"Mode: git blocked for external runner {eff_runner!r} "
                f"(allow_git_mode=false); handoff to native {clean_role}."
            ),
            evidence=[
                f"runner={eff_runner}",
                "mode=git",
                "allow_git_mode=false",
                "handoff=native",
            ],
            unverified=["No external CLI execution occurred; awaiting native host subagent."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
        )

    if not isinstance(effective_prompt, str) or not effective_prompt.strip():
        raise ValueError("A non-empty prompt (or --prompt-file) is required")

    # Step 3: Validate cwd and optional plan_path containment/headers.
    try:
        cwd_abs, resolved_cwd = _validate_cwd(cwd)
        if plan_path is not None:
            _validate_plan_path(plan_path, cwd_abs, resolved_cwd)
    except (ValueError, FileNotFoundError, OSError) as exc:
        return _make_payload(
            status="BLOCKED: env",
            summary=f"Workspace/plan validation failed: {exc}",
            evidence=[f"runner={eff_runner}", f"cwd={cwd}"],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
        )

    # Step 4: Detect Windows OneDrive / cloud reparse-point directories.
    warnings, cloud_block_msg = _inspect_onedrive_and_cloud_reparse(cwd_abs, env_map)
    for warn in warnings:
        print(f"paddock runner warning: {_redact_text(warn, secret_values)}", file=sys.stderr)
    if cloud_block_msg is not None:
        return _make_payload(
            status="BLOCKED: env",
            summary=cloud_block_msg,
            evidence=[f"runner={eff_runner}", f"cwd={cwd_abs}", *warnings],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
            warnings=warnings,
        )

    # Step 5: Preflight binary, api_key_env, and extra_env_passthrough.
    on_error = str(eff_cfg.get("on_error") or models.DEFAULT_RUNNER_ON_ERROR)
    resolved_binary, preflight_errors = _run_preflight(eff_cfg, env_map)
    if preflight_errors or resolved_binary is None:
        err_text = "; ".join(preflight_errors) or "Runner preflight failed"
        if on_error == "fallback_native":
            return _make_payload(
                status="FALLBACK_NATIVE",
                handoff="native",
                reason="preflight_failed",
                summary=f"Runner {eff_runner!r} preflight failed ({err_text}); handing back to native {clean_role}.",
                evidence=[
                    f"runner={eff_runner}",
                    f"on_error={on_error}",
                    f"preflight_error={err_text}",
                    "handoff=native",
                ],
                unverified=["External CLI preflight failed; awaiting native host subagent."],
                changed_files=[],
                secret_values=secret_values,
                runner=eff_runner,
                platform=clean_platform,
                role=clean_role,
                warnings=warnings,
            )
        return _make_payload(
            status="BLOCKED: env",
            summary=f"Runner {eff_runner!r} preflight failed: {err_text}",
            evidence=[f"runner={eff_runner}", f"on_error={on_error}", f"preflight_error={err_text}"],
            unverified=["External CLI was not executed."],
            changed_files=[],
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
            warnings=warnings,
        )

    # Step 6: Build adapter invocation, snapshot pre-run git state, and execute.
    profile = str(eff_cfg.get("profile") or models.DEFAULT_RUNNER_PROFILE)
    timeout_seconds = int(eff_cfg.get("timeout_seconds") or models.DEFAULT_RUNNER_TIMEOUT)
    pre_snapshot = _snapshot_git_state(resolved_cwd)

    invocation: AdapterInvocation | None = None
    stdout_text = ""
    stderr_text = ""
    exit_code: int | None = None
    timed_out = False
    exec_error: str | None = None
    changed_files: list[str] = []
    diff_stat = ""
    diff_notes: list[str] = []

    try:
        invocation = adapter.build_invocation(
            binary=str(eff_cfg.get("binary") or models.DEFAULT_RUNNER_BINARY),
            profile=profile,
            model=eff_model,
            effort=eff_effort,
            prompt=effective_prompt,
            cwd=resolved_cwd,
            env=env_map,
            resolved_binary=resolved_binary,
        )
        child_env = dict(env_map)
        child_env.update(invocation.env_overrides)

        try:
            proc = subprocess.run(
                invocation.argv,
                shell=False,
                cwd=str(resolved_cwd),
                env=child_env,
                input=invocation.stdin_text,
                timeout=timeout_seconds,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            exit_code = proc.returncode
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout_text = _coerce_text(exc.stdout)
            stderr_text = _coerce_text(exc.stderr)
            exec_error = f"External runner {eff_runner!r} timed out after {timeout_seconds}s"
        except (OSError, subprocess.SubprocessError) as exc:
            exec_error = f"External runner {eff_runner!r} execution failed: {exc}"
    except (ValueError, FileNotFoundError, OSError) as exc:
        exec_error = f"Failed to prepare runner invocation: {exc}"
    finally:
        if invocation is not None:
            _cleanup_paths(invocation.cleanup_paths)
        # Step 7: Always compute post-run changed_files (including partial edits on failure/timeout).
        changed_files, diff_stat, diff_notes = _capture_git_changes(resolved_cwd, pre_snapshot)

    cmd_str = _command_display(invocation.argv, secret_values) if invocation is not None else resolved_binary
    all_notes = [*(invocation.notes if invocation is not None else []), *diff_notes]
    all_warnings = [*warnings, *(invocation.warnings if invocation is not None else [])]

    # Step 8: Redact and write log file under <PADDOCK_HOME>/logs/runners/<ts>-<role>.log.
    try:
        log_path = _write_runner_log(
            role=clean_role,
            home=home,
            command_display=cmd_str,
            cwd=resolved_cwd,
            exit_code=exit_code,
            timed_out=timed_out,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            warnings=all_warnings,
            notes=all_notes,
            secret_values=secret_values,
        )
    except (ValueError, OSError) as exc:
        return _make_payload(
            status="BLOCKED: env",
            summary=f"Failed to write runner log safely: {exc}",
            evidence=[f"runner={eff_runner}", f"command={cmd_str}"],
            unverified=["Runner log could not be persisted; partial workspace edits may exist."],
            changed_files=changed_files,
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
            exit_code=exit_code,
            warnings=all_warnings,
        )

    redacted_stdout_tail = _bounded_tail(_redact_text(stdout_text, secret_values))
    redacted_stderr_tail = _bounded_tail(_redact_text(stderr_text, secret_values))
    evidence = [
        f"runner={eff_runner}",
        f"adapter={adapter_name}",
        f"command={cmd_str}",
        f"exit_code={exit_code}",
        f"log_path={log_path}",
    ]
    if diff_stat:
        evidence.append(f"git_diff_stat:\n{diff_stat}")
    if redacted_stdout_tail:
        evidence.append(f"stdout_tail:\n{redacted_stdout_tail}")
    if redacted_stderr_tail:
        evidence.append(f"stderr_tail:\n{redacted_stderr_tail}")

    if exit_code == 0 and not timed_out and exec_error is None:
        summary_msg = f"External runner {eff_runner!r} completed ({len(changed_files)} file(s) changed)."
        unverified = ["Awaiting native verifier"]
        if not pre_snapshot.get("is_git"):
            unverified.append("Git repository not detected; changed_files tracking skipped.")
        return _make_payload(
            status="DONE",
            summary=summary_msg,
            evidence=evidence,
            unverified=unverified,
            changed_files=changed_files,
            secret_values=secret_values,
            runner=eff_runner,
            platform=clean_platform,
            role=clean_role,
            log_path=log_path,
            exit_code=exit_code,
            warnings=all_warnings,
        )

    failure_summary = exec_error or (
        f"External runner {eff_runner!r} exited with code {exit_code}"
    )
    if redacted_stderr_tail:
        last_err_line = redacted_stderr_tail.splitlines()[-1]
        failure_summary = f"{failure_summary}: {last_err_line}"

    unverified_fail = ["External runner did not complete cleanly; inspect log and partial changed_files."]
    return _make_payload(
        status="BLOCKED: env",
        summary=failure_summary,
        evidence=evidence,
        unverified=unverified_fail,
        changed_files=changed_files,
        secret_values=secret_values,
        runner=eff_runner,
        platform=clean_platform,
        role=clean_role,
        log_path=log_path,
        exit_code=exit_code,
        warnings=all_warnings,
    )


def test_runner(
    name: str,
    *,
    runner_config: dict[str, Any] | None = None,
    cwd: str | Path = ".",
    home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    prompt: str = "Reply with OK only.",
) -> dict[str, Any]:
    """Run preflight checks and a minimal smoke invocation for configured runner `name`."""
    clean_name = models.validate_runner_name(name)
    env_map = dict(os.environ) if env is None else dict(env)

    if runner_config is None:
        runners = models.resolve_runners(cwd, home=home)
        if clean_name not in runners:
            raise ValueError(
                f"Unknown runner {clean_name!r}; register it first with runner-add"
            )
        cfg = runners[clean_name]
    else:
        cfg = models._validate_runner_entry(clean_name, runner_config)

    secret_values = _collect_secret_values(cfg, env_map)
    adapter_name = str(cfg.get("adapter") or "")
    adapter = ADAPTER_REGISTRY.get(adapter_name)
    if adapter is None:
        err = f"Unregistered runner adapter {adapter_name!r} for runner {clean_name!r}"
        return {
            "ok": False,
            "status": "BLOCKED: env",
            "runner": clean_name,
            "adapter": adapter_name,
            "error": err,
            "summary": err,
        }

    try:
        cwd_abs, resolved_cwd = _validate_cwd(cwd)
    except (ValueError, FileNotFoundError, OSError) as exc:
        err = _redact_text(f"Workspace validation failed: {exc}", secret_values)
        return {
            "ok": False,
            "status": "BLOCKED: env",
            "runner": clean_name,
            "adapter": adapter_name,
            "error": err,
            "summary": err,
        }

    warnings, cloud_block_msg = _inspect_onedrive_and_cloud_reparse(cwd_abs, env_map)
    redacted_warnings = _redact_list(warnings, secret_values)
    if cloud_block_msg is not None:
        err = _redact_text(cloud_block_msg, secret_values)
        return {
            "ok": False,
            "status": "BLOCKED: env",
            "runner": clean_name,
            "adapter": adapter_name,
            "error": err,
            "summary": err,
            "warnings": redacted_warnings,
        }

    resolved_binary, preflight_errors = _run_preflight(cfg, env_map)
    if preflight_errors or resolved_binary is None:
        err = _redact_text("; ".join(preflight_errors) or "Runner preflight failed", secret_values)
        return {
            "ok": False,
            "status": "BLOCKED: env",
            "runner": clean_name,
            "adapter": adapter_name,
            "error": err,
            "summary": err,
            "warnings": redacted_warnings,
        }

    profile = str(cfg.get("profile") or models.DEFAULT_RUNNER_PROFILE)
    timeout_seconds = min(60, int(cfg.get("timeout_seconds") or models.DEFAULT_RUNNER_TIMEOUT))
    invocation: AdapterInvocation | None = None
    stdout_text = ""
    stderr_text = ""
    exit_code: int | None = None
    timed_out = False
    exec_error: str | None = None

    try:
        invocation = adapter.build_invocation(
            binary=str(cfg.get("binary") or models.DEFAULT_RUNNER_BINARY),
            profile=profile,
            model=None,
            effort=None,
            prompt=prompt,
            cwd=resolved_cwd,
            env=env_map,
            resolved_binary=resolved_binary,
        )
        child_env = dict(env_map)
        child_env.update(invocation.env_overrides)
        try:
            proc = subprocess.run(
                invocation.argv,
                shell=False,
                cwd=str(resolved_cwd),
                env=child_env,
                input=invocation.stdin_text,
                timeout=timeout_seconds,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            exit_code = proc.returncode
            stdout_text = proc.stdout or ""
            stderr_text = proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout_text = _coerce_text(exc.stdout)
            stderr_text = _coerce_text(exc.stderr)
            exec_error = f"Smoke test for runner {clean_name!r} timed out after {timeout_seconds}s"
        except (OSError, subprocess.SubprocessError) as exc:
            exec_error = f"Smoke test for runner {clean_name!r} failed: {exc}"
    except (ValueError, FileNotFoundError, OSError) as exc:
        exec_error = f"Failed to prepare smoke invocation: {exc}"
    finally:
        if invocation is not None:
            _cleanup_paths(invocation.cleanup_paths)

    cmd_str = _command_display(invocation.argv, secret_values) if invocation is not None else resolved_binary
    log_path: Path | None = None
    try:
        log_path = _write_runner_log(
            role="runner-test",
            home=home,
            command_display=cmd_str,
            cwd=resolved_cwd,
            exit_code=exit_code,
            timed_out=timed_out,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            warnings=redacted_warnings,
            notes=invocation.notes if invocation is not None else [],
            secret_values=secret_values,
        )
    except (ValueError, OSError) as exc:
        err = _redact_text(f"Failed to write runner log safely: {exc}", secret_values)
        return {
            "ok": False,
            "status": "BLOCKED: env",
            "runner": clean_name,
            "adapter": adapter_name,
            "error": err,
            "summary": err,
            "warnings": redacted_warnings,
        }

    redacted_stdout = _bounded_tail(_redact_text(stdout_text, secret_values))
    redacted_stderr = _bounded_tail(_redact_text(stderr_text, secret_values))

    if exit_code == 0 and not timed_out and exec_error is None:
        return {
            "ok": True,
            "status": "OK",
            "message": "OK",
            "runner": clean_name,
            "adapter": adapter_name,
            "binary": resolved_binary,
            "profile": profile,
            "log_path": str(log_path),
            "stdout_tail": redacted_stdout,
            "warnings": redacted_warnings,
        }

    err = _redact_text(
        exec_error or f"Smoke test exited with code {exit_code}",
        secret_values,
    )
    if redacted_stderr:
        err = f"{err}: {redacted_stderr.splitlines()[-1]}"
    return {
        "ok": False,
        "status": "BLOCKED: env",
        "runner": clean_name,
        "adapter": adapter_name,
        "binary": resolved_binary,
        "profile": profile,
        "exit_code": exit_code,
        "log_path": str(log_path),
        "error": err,
        "summary": err,
        "stderr_tail": redacted_stderr,
        "warnings": redacted_warnings,
    }


def _format_text_result(result: dict[str, Any]) -> str:
    lines = [
        f"Status: {result.get('status')}",
        f"Summary: {result.get('summary')}",
    ]
    if result.get("runner"):
        lines.append(f"Runner: {result['runner']}")
    if result.get("handoff"):
        lines.append(f"Handoff: {result['handoff']}")
    if result.get("log_path"):
        lines.append(f"Log: {result['log_path']}")
    changed = result.get("changed_files") or []
    lines.append(f"Changed files ({len(changed)}): {', '.join(changed) if changed else '(none)'}")
    for item in result.get("evidence") or []:
        lines.append(f"Evidence: {item}")
    for item in result.get("unverified") or []:
        lines.append(f"Unverified: {item}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="runner.py",
        description="Execute a Paddock role task via a configured external CLI runner.",
    )
    parser.add_argument(
        "--platform",
        choices=models.PLATFORMS,
        default="antigravity",
        help="Target host platform for role/runner lookup (default: antigravity)",
    )
    parser.add_argument(
        "--role",
        choices=models.ROLES,
        default="implementer",
        help="Paddock role to execute (default: implementer)",
    )
    parser.add_argument(
        "--cwd",
        default=".",
        help="Target workspace/worktree directory (default: .)",
    )
    prompt_group = parser.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt", default=None, help="Inline task prompt text")
    prompt_group.add_argument("--prompt-file", default=None, help="Path to UTF-8 task prompt file")
    parser.add_argument(
        "--plan-path",
        default=None,
        help="Optional approved plan path (verified contained inside --cwd with Agent:/Files:)",
    )
    parser.add_argument(
        "--mode",
        default=None,
        help="Optional execution mode (quick, diagnose, git, lookup)",
    )
    parser.add_argument(
        "--runner",
        default=None,
        help="Explicit runner name (overrides role lookup)",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="Optional external model override",
    )
    parser.add_argument(
        "--effort",
        choices=models.EFFORTS,
        default=None,
        help="Optional effort override (low, medium, high)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit WORKER_SCHEMA JSON output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    use_json = bool(args.json)

    try:
        res = execute_task(
            platform=args.platform,
            role=args.role,
            cwd=args.cwd,
            prompt=args.prompt,
            prompt_file=args.prompt_file,
            plan_path=args.plan_path,
            mode=args.mode,
            runner=args.runner,
            model=args.model,
            effort=args.effort,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        err_payload = {
            "status": "BLOCKED: env",
            "summary": str(exc),
            "evidence": [],
            "unverified": ["External CLI was not executed."],
            "changed_files": [],
        }
        if use_json:
            print(json.dumps(err_payload, indent=2, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    if use_json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        print(_format_text_result(res))

    return 0 if res.get("status") in ("DONE", "FALLBACK_NATIVE") else 1


if __name__ == "__main__":
    raise SystemExit(main())
