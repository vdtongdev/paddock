# /// script
# requires-python = ">=3.12"
# ///
"""Antigravity lifecycle hook handler for Paddock (`SessionStart`, `PreToolUse`, `Stop`)."""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any


def _import_core_module(module_name: str, repo_subdir: Path):
    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    if len(here.parents) >= 3:
        repo_root = here.parents[2]
        if (repo_root / "scripts" / "sync.py").is_file():
            candidates.append(repo_root / repo_subdir)
        candidates.append(here / "paddock_core")
        if repo_root / repo_subdir not in candidates:
            candidates.append(repo_root / repo_subdir)
    else:
        candidates.append(here / "paddock_core")
    for cand in candidates:
        if (cand / f"{module_name}.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return __import__(module_name)
    raise ImportError(f"Unable to locate Paddock {module_name}.py")


memory = _import_core_module("memory", Path("core") / "memory")
try:
    models = _import_core_module("models", Path("core") / "config")
except ImportError:
    models = None

AGY_ROLES: tuple[str, ...] = ("generalist", "implementer", "ui", "planner", "verifier")
PADDOCK_AGENTS = {f"paddock-{role}" for role in AGY_ROLES}
DEFAULT_AGY_MODELS: dict[str, dict[str, str]] = {
    "generalist": {"swarm_model": "gemini-4-hydrogen-medium", "subagent_alias": "flash"},
    "implementer": {"swarm_model": "gemini-4-neon-medium", "subagent_alias": "pro"},
    "ui": {"swarm_model": "gemini-4-neon-medium", "subagent_alias": "pro"},
    "planner": {"swarm_model": "gemini-4-neon-medium", "subagent_alias": "pro"},
    "verifier": {"swarm_model": "gemini-4-neon-medium", "subagent_alias": "pro"},
}
SWARM_WORKER_RE = re.compile(
    r"^(?:paddock-)?(generalist|implementer|ui|planner|verifier)(?:-[A-Za-z0-9]+)?$",
    re.IGNORECASE,
)
INJECTED_MARKER = "<!-- paddock:injected -->"
VERIFY_RULES = (
    "PADDOCK VERIFICATION CONTRACT:\n"
    "- Report only observed-this-session facts (`command + output`, `file:line`, or `URL + quote`).\n"
    "- End your standalone reply with `## Evidence` and `## Unverified` sections.\n"
    "- Mark new model-checked memory entries `verified: model` (never `human`)."
)
MAX_SESSION_MSG_CHARS = 19500
BRANCH_GUARD_DENY = (
    "Paddock branch-guard: direct edits on 'main'/'master' are blocked outside "
    "docs/specs/, docs/plans/, and ~/.paddock/. Use a feature worktree (.worktrees/<slug>)."
)

SPEC_REF_RE = re.compile(r"docs[/\\]specs[/\\]([A-Za-z0-9._-]+\.md)")
PLAN_REF_RE = re.compile(r"docs[/\\]plans[/\\]([A-Za-z0-9._-]+\.md)")
PATH_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.*-]+)+)")
MODE_RE = re.compile(r"\bMode:\s*(quick|diagnose|git|lookup)\b", re.IGNORECASE)
WORKTREE_MCP_SERVERS = frozenset({"paddock_paddock-worktree", "paddock-worktree"})

RUNNER_WORD_RE = re.compile(r'(?:^|[\s/\\"\'])runner\.py(?=$|[\s"\'])')
PYTHON_EXE_RE = re.compile(r"\A(?:python(?:\d+(?:\.\d+)*)?|py)\Z")
VALID_RUNNER_MODES = frozenset({"quick", "diagnose", "git", "lookup"})
VALID_PLATFORMS = frozenset({"antigravity", "claude", "codex", "copilot", "pi"})
RUNNER_ROLES = frozenset({"generalist", "implementer", "ui", "planner", "builder", "verifier"})
SHELL_CHAIN_TOKENS = frozenset({";", "&&", "||", "&"})
SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "pwsh", "powershell", "cmd"})
DRIVE_ONLY_RE = re.compile(r"\A(?:[A-Za-z]:[\\/]?|/+)\Z")
ENV_ASSIGN_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*=.*\Z")
WIN_BACKSLASH_PATH_RE = re.compile(r"\A(?:[A-Za-z]:\\|\\\\|\.\\|\.\.\\)")
RUNNER_VALUE_FLAGS = frozenset(
    {
        "--platform",
        "--role",
        "--cwd",
        "--plan-path",
        "--mode",
        "--runner",
        "--model",
        "--effort",
        "--prompt",
        "--prompt-file",
    }
)
RUNNER_BOOL_FLAGS = frozenset({"--json", "-h", "--help"})
RUNNER_PATH_FLAGS = frozenset({"--cwd", "--plan-path", "--prompt-file"})
UV_GLOBAL_VALUE_FLAGS = frozenset(
    {"--directory", "-C", "--project", "--python", "-p", "--cache-dir", "--config-file", "--color"}
)
UV_RUN_VALUE_FLAGS = frozenset(
    {
        "--directory",
        "-C",
        "--project",
        "--package",
        "--python",
        "-p",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--from",
        "--index",
        "--index-url",
        "--extra-index-url",
        "--find-links",
        "--env-file",
        "--group",
        "--only-group",
    }
)


def _is_symlink_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def default_response(event: str) -> dict[str, Any]:
    if event == "SessionStart":
        return {"injectSteps": []}
    if event == "PreToolUse":
        return {"decision": "allow"}
    if event == "Stop":
        return {"decision": "allow"}
    return {}


def _resolve_cwd(payload: dict[str, Any]) -> Path:
    raw = payload.get("cwd")
    if not raw and isinstance(payload.get("workspacePaths"), list) and payload["workspacePaths"]:
        raw = payload["workspacePaths"][0]
    return Path(str(raw or ".")).expanduser().resolve()


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_exempt_doc_path(target: Path, repo_root: Path) -> bool:
    try:
        rel = target.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = target.as_posix().replace("\\", "/")
    return rel.startswith("docs/specs/") or rel.startswith("docs/plans/")


def _git_branch(path_hint: Path, cwd: Path) -> str | None:
    probe = path_hint if path_hint.is_dir() else path_hint.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.exists():
        probe = cwd
    try:
        proc = subprocess.run(
            ["git", "-C", str(probe), "branch", "--show-current"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _read_transcript_lines(transcript_path: str | None) -> list[dict[str, Any]]:
    if not transcript_path:
        return []
    p = Path(transcript_path)
    if not p.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    except OSError:
        return []
    return records


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        clean = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _last_user_input_ts(transcript_path: str | None) -> float | None:
    latest: float | None = None
    for obj in _read_transcript_lines(transcript_path):
        if obj.get("type") == "USER_INPUT" and obj.get("source") in ("USER_EXPLICIT", None, ""):
            ts = _parse_iso_ts(obj.get("created_at"))
            if ts is not None:
                latest = ts
    return latest


def _check_approval_gate(file_path: Path, last_user_ts: float | None, gate_name: str) -> str | None:
    if last_user_ts is None:
        return None
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        return None
    if mtime > last_user_ts + 1.0:
        return (
            f"Paddock {gate_name}: '{file_path.name}' was modified after the latest user message. "
            "Present it to the user and obtain explicit approval before dispatching."
        )
    return None


def _extract_path_candidates(text: str) -> list[str]:
    paths: list[str] = []
    for match in PATH_TOKEN_RE.finditer(text):
        tok = match.group(1).replace("\\", "/").strip("`'\"),.;:")
        if tok and "://" not in tok:
            paths.append(tok)
    return list(dict.fromkeys(paths))


def _resolve_relative_candidate(
    rel: Path,
    cwd: Path,
    *priority_bases: Path | None,
) -> Path:
    """Resolve relative `rel` across priority bases, `cwd`, and git `repo_root`."""
    bases: list[Path] = []
    for base in (*priority_bases, cwd):
        if base is not None:
            resolved = base.resolve()
            if resolved not in bases:
                bases.append(resolved)
    for base in list(bases):
        root = memory.resolve_repo_root(base)
        if root not in bases:
            bases.append(root)
    for base in bases:
        cand = (base / rel).resolve()
        if cand.exists():
            return cand
    fallback = bases[0] if bases else cwd.resolve()
    return (fallback / rel).resolve()


def _resolve_dir_arg(raw_dir: Any, cwd: Path) -> Path | None:
    """Resolve an optional directory argument against `cwd` and git `repo_root`."""
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    p = Path(raw_dir.strip()).expanduser()
    if p.is_absolute():
        return p.resolve()
    return _resolve_relative_candidate(p, cwd)


def _resolve_doc_ref(
    cwd: Path,
    text: str,
    kind: str,
    *,
    priority_base: Path | None = None,
) -> Path | None:
    pattern = SPEC_REF_RE if kind == "specs" else PLAN_REF_RE
    m = pattern.search(text)
    if not m:
        return None
    rel = Path("docs") / kind / m.group(1)
    return _resolve_relative_candidate(rel, cwd, priority_base)


def _format_traps_block(cwd: Path, paths: list[str]) -> str:
    sel = memory.select(cwd, paths=paths or None, traps_only=True)
    entries = sel.get("entries", [])
    if not entries:
        return ""
    lines = ["MATCHED PADDOCK TRAPS:"]
    for entry in entries[:4]:
        lines.append(f"- [[{entry['name']}]] ({entry['layer']}): {entry['description']}")
        body = entry.get("body", "").strip()
        if body:
            lines.append(body[:600])
    return "\n".join(lines)


def _default_role_entry(role: str) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        DEFAULT_AGY_MODELS.get(role, {"swarm_model": "gemini-4-neon-medium", "subagent_alias": "pro"})
    )
    base["model"] = base["swarm_model"]
    base["effort"] = None
    base["runner"] = "native"
    base["runner_config"] = None
    return base


def _merge_role_entry(base: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    for key in ("swarm_model", "subagent_alias", "model", "effort", "runner"):
        val = entry.get(key)
        if isinstance(val, str) and val:
            base[key] = val
    runner_cfg = entry.get("runner_config")
    if isinstance(runner_cfg, dict):
        base["runner_config"] = dict(runner_cfg)
    return base


def _resolve_antigravity_models(cwd: Path) -> dict[str, dict[str, Any]]:
    resolved: dict[str, dict[str, Any]] = {r: _default_role_entry(r) for r in AGY_ROLES}
    if models is None:
        return resolved
    try:
        plat_map = models.resolve_platform("antigravity", cwd)
        if isinstance(plat_map, dict):
            for role in AGY_ROLES:
                entry = plat_map.get(role)
                if isinstance(entry, dict):
                    _merge_role_entry(resolved[role], entry)
    except Exception as exc:
        print(f"[paddock agy_hooks fail-open] models resolve failed: {exc}", file=sys.stderr)
    return resolved


def _resolve_antigravity_role(cwd: Path, role: str) -> dict[str, Any]:
    fallback = _default_role_entry(role)
    if models is None:
        return fallback
    try:
        entry = models.resolve_role("antigravity", role, cwd)
        if isinstance(entry, dict):
            _merge_role_entry(fallback, entry)
    except Exception as exc:
        print(f"[paddock agy_hooks fail-open] role '{role}' resolve failed: {exc}", file=sys.stderr)
    return fallback


def _format_session_models_line(cwd: Path) -> str:
    resolved = _resolve_antigravity_models(cwd)
    parts: list[str] = []
    for role in AGY_ROLES:
        info = resolved[role]
        runner_name = str(info.get("runner") or "native")
        if runner_name != "native":
            ext_model = str(info.get("model") or info["swarm_model"])
            parts.append(f"{role}=runner:{runner_name}:{ext_model} ({info['subagent_alias']})")
        else:
            parts.append(f"{role}={info['swarm_model']} ({info['subagent_alias']})")
    return "Paddock Antigravity models (swarm / subagent_alias): " + ", ".join(parts)


def handle_session_start(payload: dict[str, Any]) -> dict[str, Any]:
    cwd = _resolve_cwd(payload)
    idx = memory.index(cwd)
    stale_res = memory.stale(cwd)

    sections: list[str] = []
    for layer in ("project", "user"):
        mdir = memory.layer_dir(cwd, layer)
        mem_file = mdir / "MEMORY.md"
        if mem_file.is_file():
            content = mem_file.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                sections.append(f"### Paddock {layer.capitalize()} Memory ({mdir})\n{content}")

    if stale_res.get("entries"):
        stale_lines = [
            f"- [[{e['name']}]] ({e['layer']}, stale_after={e['stale_after']})"
            for e in stale_res["entries"][:10]
        ]
        sections.append("### Stale Memory Reminders\n" + "\n".join(stale_lines))

    if idx.get("notices"):
        sections.append("### Memory Notices\n" + "\n".join(f"- {n}" for n in idx["notices"]))

    if idx.get("problems"):
        capped = memory.format_problems_capped(idx["problems"], limit=3000)
        if capped:
            sections.append(f"### Memory Validation Problems\n{capped}")

    models_line = _format_session_models_line(cwd)
    body = "\n\n".join(sections)
    if body:
        budget = MAX_SESSION_MSG_CHARS - len(models_line) - 2
        if len(body) > budget:
            trunc_marker = "\n...<truncated>"
            keep = max(0, budget - len(trunc_marker))
            body = body[:keep] + trunc_marker
        full = f"{body}\n\n{models_line}"
    else:
        full = models_line

    if len(full) > MAX_SESSION_MSG_CHARS:
        full = full[: MAX_SESSION_MSG_CHARS - 20] + "\n...<truncated>"
    return {"injectSteps": [{"systemMessage": {"systemMessage": full}}]}


def _handle_branch_guard(cwd: Path, args: dict[str, Any]) -> dict[str, Any]:
    raw_path = args.get("Path") or args.get("TargetFile") or args.get("path") or ""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"decision": "allow"}
    p = Path(raw_path)
    target = p.resolve() if p.is_absolute() else (cwd / p).resolve()
    repo_root = memory.resolve_repo_root(cwd)
    if _is_under(target, memory.paddock_home()) or _is_exempt_doc_path(target, repo_root):
        return {"decision": "allow"}
    branch = _git_branch(target, cwd)
    if branch in ("main", "master"):
        return {"decision": "deny", "reason": BRANCH_GUARD_DENY}
    return {"decision": "allow"}


def _validate_git_mode(prompt: str) -> str | None:
    if "--tags" in prompt or "--follow-tags" in prompt:
        return "Paddock Mode: git forbids pushing tags (--tags / --follow-tags)."
    if re.search(r"\bbranch\s+-D\b", prompt) or re.search(r"worktree\s+remove\s+.*--force", prompt):
        return "Paddock Mode: git forbids force-deleting branches/worktrees without user confirmation."
    if re.search(r"\bgit\s+commit\b[^\n]*\s-m\b", prompt) or re.search(r"\bcommit\s+-m\s+['\"]", prompt):
        return "Paddock Mode: git requires intent only; never dictate literal commit messages."
    return None


def _validate_plan_file(plan_file: Path, last_user_ts: float | None) -> str | None:
    if not plan_file.is_file():
        return f"Paddock plan-gate: referenced plan does not exist: {plan_file}"
    text = plan_file.read_text(encoding="utf-8", errors="replace")
    if "Agent:" not in text or "Files:" not in text:
        return f"Paddock plan-gate: plan '{plan_file.name}' must declare 'Agent:' and 'Files:' per task."
    return _check_approval_gate(plan_file, last_user_ts, "Approval Gate 2")


def _handle_run_workflow_gate(cwd: Path, args: dict[str, Any], last_user_ts: float | None) -> dict[str, Any]:
    script_path = str(args.get("ScriptPath") or "")
    wf_args = args.get("Args") if isinstance(args.get("Args"), dict) else {}
    script_text = str(args.get("Script") or "")

    plan_arg = wf_args.get("plan_path")
    is_paddock_build = "build_plan.py" in script_path or isinstance(plan_arg, str)
    if not is_paddock_build:
        return {"decision": "allow"}

    worktree_dir = _resolve_dir_arg(wf_args.get("worktree"), cwd)
    if isinstance(plan_arg, str) and plan_arg.strip():
        p = Path(plan_arg.strip())
        plan_file = p.resolve() if p.is_absolute() else _resolve_relative_candidate(p, cwd, worktree_dir)
    else:
        plan_file = _resolve_doc_ref(cwd, script_text, "plans", priority_base=worktree_dir)

    if plan_file is None:
        return {
            "decision": "deny",
            "reason": "Paddock plan-gate: build_plan.py requires Args.plan_path naming docs/plans/<file>.md.",
        }

    err = _validate_plan_file(plan_file, last_user_ts)
    if err:
        return {"decision": "deny", "reason": err}
    return {"decision": "allow"}


def _handle_call_mcp_tool_gate(
    cwd: Path, args: dict[str, Any], last_user_ts: float | None
) -> dict[str, Any]:
    """Enforce Approval Gate 2 on `worktree_create` and user confirmation on `worktree_remove`."""
    server_name = str(args.get("ServerName") or args.get("server_name") or "").strip()
    if server_name not in WORKTREE_MCP_SERVERS:
        return {"decision": "allow"}

    mcp_tool = str(args.get("ToolName") or args.get("tool_name") or "").strip()
    raw_mcp_args = args.get("Arguments")
    if not isinstance(raw_mcp_args, dict):
        raw_mcp_args = args.get("arguments")
    mcp_args = raw_mcp_args if isinstance(raw_mcp_args, dict) else {}

    if mcp_tool == "worktree_list":
        return {"decision": "allow"}

    if mcp_tool == "worktree_create":
        raw_plan = mcp_args.get("plan_path")
        if not isinstance(raw_plan, str) or not raw_plan.strip():
            return {"decision": "allow"}
        arg_cwd = _resolve_dir_arg(mcp_args.get("cwd"), cwd)
        p = Path(raw_plan.strip())
        plan_file = p.resolve() if p.is_absolute() else _resolve_relative_candidate(p, cwd, arg_cwd)
        err = _validate_plan_file(plan_file, last_user_ts)
        if err:
            return {"decision": "deny", "reason": err}
        return {"decision": "allow"}

    if mcp_tool == "worktree_remove":
        slug = str(mcp_args.get("slug") or "").strip()
        delete_branch = bool(mcp_args.get("delete_branch", False))
        return {
            "decision": "ask",
            "reason": (
                f"Confirm removing worktree '.worktrees/{slug}' "
                f"(delete_branch={delete_branch}). Non-force only."
            ),
        }

    return {"decision": "allow"}


def _extract_swarm_role(name: str) -> str | None:
    match = SWARM_WORKER_RE.fullmatch(name.strip())
    if not match:
        return None
    return match.group(1).lower()


def _validate_worker_dispatch(
    cwd: Path,
    role: str,
    text: str,
    last_user_ts: float | None,
    *,
    field_label: str,
) -> str | None:
    if role == "planner":
        spec_file = _resolve_doc_ref(cwd, text, "specs")
        plan_file = _resolve_doc_ref(cwd, text, "plans")
        if spec_file is not None:
            if not spec_file.is_file():
                return f"Paddock plan-gate: referenced spec does not exist: {spec_file}"
            return _check_approval_gate(spec_file, last_user_ts, "Approval Gate 1")
        if plan_file is None or not plan_file.is_file():
            return (
                "Paddock plan-gate: paddock-planner requires an approved "
                "docs/specs/<file>.md (or existing plan to revise)."
            )
        return None

    mode_match = MODE_RE.search(text)
    plan_file = _resolve_doc_ref(cwd, text, "plans")
    if not mode_match and plan_file is None:
        return (
            "Paddock plan-gate: specify 'Mode: quick|diagnose|git|lookup' "
            f"or name an approved docs/plans/<file>.md in {field_label}."
        )
    if plan_file is not None and not mode_match:
        err = _validate_plan_file(plan_file, last_user_ts)
        if err:
            return err
    if mode_match and mode_match.group(1).lower() == "git":
        return _validate_git_mode(text)
    return None


def _build_injected_text(cwd: Path, text: str) -> str | None:
    if INJECTED_MARKER in text:
        return None
    paths = _extract_path_candidates(text)
    traps_block = _format_traps_block(cwd, paths)
    injected = f"{INJECTED_MARKER}\n{VERIFY_RULES}"
    if traps_block:
        injected += f"\n\n{traps_block}"
    return f"{text}\n\n{injected}"


def _handle_invoke_subagent_gate(
    cwd: Path, args: dict[str, Any], last_user_ts: float | None
) -> dict[str, Any]:
    type_name = str(args.get("TypeName") or "")
    if type_name not in PADDOCK_AGENTS:
        return {"decision": "allow"}

    role = type_name.removeprefix("paddock-")
    prompt = str(args.get("Prompt") or "")
    err = _validate_worker_dispatch(cwd, role, prompt, last_user_ts, field_label="Prompt")
    if err:
        return {"decision": "deny", "reason": err}

    overwrite: dict[str, Any] = {}
    new_prompt = _build_injected_text(cwd, prompt)
    if new_prompt is not None:
        overwrite["Prompt"] = new_prompt

    raw_model = args.get("Model")
    caller_model = raw_model.strip() if isinstance(raw_model, str) else ""
    if caller_model in ("", "inherit"):
        alias = _resolve_antigravity_role(cwd, role).get("subagent_alias")
        if isinstance(alias, str) and alias and alias != "inherit":
            overwrite["Model"] = alias

    if overwrite:
        return {"decision": "allow", "overwrite": overwrite}
    return {"decision": "allow"}


def _handle_swarm_gate(
    cwd: Path, args: dict[str, Any], last_user_ts: float | None
) -> dict[str, Any]:
    action = str(args.get("action") or "").strip().lower()
    if action != "add":
        return {"decision": "allow"}

    role = _extract_swarm_role(str(args.get("name") or ""))
    if role is None:
        return {"decision": "allow"}

    brief = str(args.get("brief") or "")
    err = _validate_worker_dispatch(cwd, role, brief, last_user_ts, field_label="brief")
    if err:
        return {"decision": "deny", "reason": err}

    overwrite: dict[str, Any] = {}
    new_brief = _build_injected_text(cwd, brief)
    if new_brief is not None:
        overwrite["brief"] = new_brief

    raw_model = args.get("model")
    caller_model = raw_model.strip() if isinstance(raw_model, str) else ""
    if not caller_model:
        swarm_model = _resolve_antigravity_role(cwd, role).get("swarm_model")
        if isinstance(swarm_model, str) and swarm_model:
            overwrite["model"] = swarm_model

    if overwrite:
        return {"decision": "allow", "overwrite": overwrite}
    return {"decision": "allow"}


def _token_basename(tok: str) -> str:
    return tok.replace("\\", "/").rsplit("/", 1)[-1]


def _strip_matching_quotes(tok: str) -> str:
    if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
        return tok[1:-1]
    return tok


def _looks_like_runner_invocation_raw(command: str) -> bool:
    if not (
        RUNNER_WORD_RE.search(command)
        or "core.config.runner" in command
        or "paddock_core.runner" in command
    ):
        return False
    stripped = command.lstrip()
    while stripped:
        head_part = stripped.split(None, 1)[0]
        if not head_part.startswith("-") and ENV_ASSIGN_RE.fullmatch(head_part):
            stripped = stripped[len(head_part) :].lstrip()
            continue
        break
    if not stripped:
        return False
    head = _strip_matching_quotes(stripped.split(None, 1)[0])
    exe = _token_basename(head).lower().removesuffix(".exe")
    return (
        exe in ("runner.py", "uv", "env")
        or exe in SHELL_WRAPPERS
        or bool(PYTHON_EXE_RE.fullmatch(exe))
    )


def _split_shell_segments(command: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and not in_single and os.name != "nt" and i + 1 < n:
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "\\" and in_double and i + 1 < n and command[i + 1] in ('"', "\\"):
            buf.append(ch)
            buf.append(command[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command.startswith("&&", i) or command.startswith("||", i):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            if ch in (";", "&", "|", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _skip_env_prefix(tokens: list[str]) -> int:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if idx == 0 and _token_basename(tok).lower().removesuffix(".exe") == "env":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] in ("-u", "-C", "--chdir", "--unset", "-S", "--split-string"):
                    idx += 2
                else:
                    idx += 1
            continue
        if not tok.startswith("-") and ENV_ASSIGN_RE.fullmatch(tok):
            idx += 1
            continue
        break
    return idx


def _scan_python_tokens(tokens: list[str], start: int) -> tuple[str, Any] | None:
    j = start
    while j < len(tokens):
        tok = tokens[j]
        if tok in SHELL_CHAIN_TOKENS:
            return None
        if tok in ("-W", "-X", "--check-hash-based-pycs"):
            j += 2
            continue
        if tok.startswith(("-W", "-X")):
            j += 1
            continue
        if tok == "-m":
            if j + 1 >= len(tokens):
                return ("error", "Paddock runner-guard: malformed `python -m` invocation.")
            mod = tokens[j + 1]
            if mod in ("core.config.runner", "paddock_core.runner"):
                return ("runner", j + 2)
            return None
        if tok.startswith("-m"):
            if tok[2:] in ("core.config.runner", "paddock_core.runner"):
                return ("runner", j + 1)
            return None
        if tok == "-c" or tok.startswith("-c") or tok == "-":
            return None
        if tok.startswith("-"):
            j += 1
            continue
        if _token_basename(tok).lower() == "runner.py":
            return ("runner", j + 1)
        return None
    return None


def _locate_runner_invocation(tokens: list[str]) -> tuple[str, Any] | None:
    if not tokens:
        return None
    idx = _skip_env_prefix(tokens)
    if idx >= len(tokens):
        return None
    exe = _token_basename(tokens[idx]).lower().removesuffix(".exe")
    if exe in SHELL_WRAPPERS:
        if any(
            RUNNER_WORD_RE.search(t) or "core.config.runner" in t or "paddock_core.runner" in t
            for t in tokens
        ):
            return (
                "error",
                "Paddock runner-guard: invoke runner.py directly without wrapping in a nested shell.",
            )
        return None
    if exe == "runner.py":
        return ("runner", idx + 1)
    if PYTHON_EXE_RE.fullmatch(exe):
        return _scan_python_tokens(tokens, idx + 1)
    if exe == "uv":
        j = idx + 1
        while j < len(tokens):
            tok = tokens[j]
            if tok in UV_GLOBAL_VALUE_FLAGS:
                j += 2
                continue
            if any(tok.startswith(f + "=") for f in UV_GLOBAL_VALUE_FLAGS) or tok.startswith("-"):
                j += 1
                continue
            if tok != "run":
                return None
            j += 1
            break
        else:
            return None

        while j < len(tokens):
            tok = tokens[j]
            if tok in SHELL_CHAIN_TOKENS:
                return None
            if tok == "--script":
                if j + 1 >= len(tokens):
                    return ("error", "Paddock runner-guard: malformed `uv run --script` invocation.")
                if _token_basename(tokens[j + 1]).lower() == "runner.py":
                    return ("runner", j + 2)
                return None
            if tok.startswith("--script="):
                if _token_basename(tok.split("=", 1)[1]).lower() == "runner.py":
                    return ("runner", j + 1)
                return None
            if tok in ("-m", "--module"):
                if j + 1 < len(tokens) and tokens[j + 1] in ("core.config.runner", "paddock_core.runner"):
                    return ("runner", j + 2)
                return None
            if tok.startswith("--module="):
                if tok.split("=", 1)[1] in ("core.config.runner", "paddock_core.runner"):
                    return ("runner", j + 1)
                return None
            if tok in UV_RUN_VALUE_FLAGS:
                j += 2
                continue
            if any(tok.startswith(f + "=") for f in UV_RUN_VALUE_FLAGS) or tok.startswith("-"):
                j += 1
                continue
            sub_exe = _token_basename(tok).lower().removesuffix(".exe")
            if sub_exe == "runner.py":
                return ("runner", j + 1)
            if PYTHON_EXE_RE.fullmatch(sub_exe):
                return _scan_python_tokens(tokens, j + 1)
            return None
    return None


def _pick_path_token(posix_val: str, win_val: str | None) -> str:
    if (
        os.name == "nt"
        and win_val is not None
        and "\\" in win_val
        and not Path(posix_val).exists()
        and (Path(win_val).exists() or bool(WIN_BACKSLASH_PATH_RE.match(win_val)))
    ):
        return win_val
    return posix_val


def _parse_runner_command(command: str) -> dict[str, Any] | None:
    """Detect and parse `runner.py` invocations in `run_command` CommandLine; fail closed on malformed args."""
    if not (
        RUNNER_WORD_RE.search(command)
        or "core.config.runner" in command
        or "paddock_core.runner" in command
    ):
        return None

    segments = _split_shell_segments(command)
    if not segments:
        return None

    matched_seg: tuple[list[str], list[str] | None, int] | None = None
    for seg in segments:
        try:
            seg_posix = shlex.split(seg, posix=True)
        except ValueError as exc:
            if _looks_like_runner_invocation_raw(seg):
                return {"error": f"Paddock runner-guard: malformed runner.py command arguments ({exc})."}
            continue

        seg_win: list[str] | None = None
        if os.name == "nt" and "\\" in seg:
            try:
                seg_win = [_strip_matching_quotes(t) for t in shlex.split(seg, posix=False)]
            except ValueError:
                seg_win = None

        loc = _locate_runner_invocation(seg_posix)
        if loc is None and seg_win is not None:
            loc = _locate_runner_invocation(seg_win)
        if loc is None:
            continue
        if loc[0] == "error":
            return {"error": loc[1]}
        if len(segments) > 1:
            return {
                "error": "Paddock runner-guard: invoke runner.py directly using `--cwd` without shell command chaining."
            }
        matched_seg = (seg_posix, seg_win, int(loc[1]))

    if matched_seg is None:
        return None

    posix_tokens, win_tokens, args_start = matched_seg
    if any(tok in SHELL_CHAIN_TOKENS for tok in posix_tokens):
        return {"error": "Paddock runner-guard: invoke runner.py directly without shell command chaining."}

    if posix_tokens[args_start:] in (["--help"], ["-h"]):
        return {"help_only": True}

    aligned_win = win_tokens if (win_tokens is not None and len(win_tokens) == len(posix_tokens)) else None
    seen: dict[str, str] = {}
    i = args_start
    while i < len(posix_tokens):
        tok = posix_tokens[i]
        if tok == "--":
            if i + 1 < len(posix_tokens):
                return {"error": "Paddock runner-guard: unexpected positional arguments for runner.py."}
            break
        if tok in RUNNER_BOOL_FLAGS:
            i += 1
            continue
        if tok.startswith("--") and "=" in tok:
            flag, raw_val = tok.split("=", 1)
            win_val = aligned_win[i].split("=", 1)[1] if (aligned_win is not None and "=" in aligned_win[i]) else None
            step = 1
        elif tok in RUNNER_VALUE_FLAGS:
            flag = tok
            if i + 1 >= len(posix_tokens):
                return {"error": f"Paddock runner-guard: missing value for `{flag}`."}
            raw_val = posix_tokens[i + 1]
            win_val = aligned_win[i + 1] if aligned_win is not None else None
            if flag != "--prompt" and raw_val.startswith("--"):
                return {"error": f"Paddock runner-guard: missing value for `{flag}` (got {raw_val!r})."}
            step = 2
        else:
            return {"error": f"Paddock runner-guard: unrecognized or malformed runner.py argument {tok!r}."}

        if flag not in RUNNER_VALUE_FLAGS:
            return {"error": f"Paddock runner-guard: unrecognized or malformed runner.py argument {flag!r}."}
        if flag != "--prompt" and not raw_val.strip():
            return {"error": f"Paddock runner-guard: empty value for `{flag}`."}
        if flag in seen:
            return {"error": f"Paddock runner-guard: duplicate `{flag}` argument."}

        seen[flag] = _pick_path_token(raw_val, win_val) if flag in RUNNER_PATH_FLAGS else raw_val
        i += step

    if "--prompt" in seen and "--prompt-file" in seen:
        return {"error": "Paddock runner-guard: specify `--prompt` or `--prompt-file`, not both."}

    raw_role = seen.get("--role", "implementer")
    role = raw_role.strip().lower()
    if role not in RUNNER_ROLES:
        return {"error": f"Paddock runner-guard: invalid `--role` {raw_role!r}."}

    raw_platform = seen.get("--platform")
    platform: str | None = None
    if raw_platform is not None:
        platform = raw_platform.strip().lower()
        if platform not in VALID_PLATFORMS:
            return {"error": f"Paddock runner-guard: invalid `--platform` {raw_platform!r}."}

    raw_mode = seen.get("--mode")
    mode: str | None = None
    if raw_mode is not None:
        cleaned_mode = raw_mode.strip()
        if cleaned_mode.lower().startswith("mode:"):
            cleaned_mode = cleaned_mode[5:].strip()
        cleaned_mode = cleaned_mode.lower()
        if cleaned_mode not in VALID_RUNNER_MODES:
            return {
                "error": (
                    f"Paddock runner-guard: invalid `--mode` {raw_mode!r}; "
                    "expected quick, diagnose, git, or lookup."
                )
            }
        mode = cleaned_mode

    return {
        "role": role,
        "platform": platform,
        "cwd": seen.get("--cwd"),
        "plan_path": seen.get("--plan-path"),
        "mode": mode,
        "runner": seen.get("--runner"),
        "prompt": seen.get("--prompt"),
        "prompt_file": seen.get("--prompt-file"),
    }


def _resolve_runner_config_for_gate(
    target_cwd: Path,
    role: str,
    explicit_runner: str | None,
) -> dict[str, Any]:
    if explicit_runner is not None:
        clean_explicit = explicit_runner.strip()
        if clean_explicit and clean_explicit != "native" and models is not None:
            try:
                runners_map = models.resolve_runners(target_cwd)
                cfg = runners_map.get(clean_explicit)
                if isinstance(cfg, dict):
                    return cfg
            except Exception as exc:
                print(f"[paddock agy_hooks fail-open] runner resolve failed: {exc}", file=sys.stderr)
        return {}
    role_info = _resolve_antigravity_role(target_cwd, role)
    cfg = role_info.get("runner_config")
    return cfg if isinstance(cfg, dict) else {}


def _handle_run_command_gate(
    cwd: Path,
    args: dict[str, Any],
    last_user_ts: float | None,
) -> dict[str, Any]:
    raw_cmd = args.get("CommandLine") or args.get("command") or ""
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return {"decision": "allow"}

    parsed = _parse_runner_command(raw_cmd)
    if parsed is None:
        return {"decision": "allow"}
    if "error" in parsed:
        return {"decision": "deny", "reason": parsed["error"]}
    if parsed.get("help_only"):
        return {"decision": "allow"}

    raw_cwd = parsed.get("cwd")
    if raw_cwd is not None:
        if DRIVE_ONLY_RE.fullmatch(raw_cwd.strip()):
            return {"decision": "deny", "reason": f"Paddock runner-guard: refusing bare root as `--cwd`: {raw_cwd!r}."}
        raw_cwd_path = Path(raw_cwd).expanduser()
        check_cwd_path = raw_cwd_path if raw_cwd_path.is_absolute() else (cwd / raw_cwd_path)
        if _is_symlink_or_junction(raw_cwd_path) or _is_symlink_or_junction(check_cwd_path):
            return {"decision": "deny", "reason": f"Paddock runner-guard: refusing symlink or junction `--cwd`: {raw_cwd!r}."}
        target_cwd = _resolve_dir_arg(raw_cwd, cwd)
        if target_cwd is None or target_cwd == target_cwd.parent or len(target_cwd.parts) <= 1:
            return {"decision": "deny", "reason": f"Paddock runner-guard: invalid `--cwd`: {raw_cwd!r}."}
        if not target_cwd.is_dir():
            return {"decision": "deny", "reason": f"Paddock runner-guard: `--cwd` directory does not exist: {target_cwd}"}
    else:
        target_cwd = cwd

    prompt_text = str(parsed.get("prompt") or "")
    raw_prompt_file = parsed.get("prompt_file")
    if raw_prompt_file is not None:
        pf_raw = Path(raw_prompt_file).expanduser()
        pf_check = pf_raw if pf_raw.is_absolute() else (target_cwd / pf_raw)
        if _is_symlink_or_junction(pf_raw) or _is_symlink_or_junction(pf_check):
            return {
                "decision": "deny",
                "reason": f"Paddock runner-guard: refusing symlink or junction `--prompt-file`: {raw_prompt_file!r}.",
            }
        pf_resolved = (
            pf_raw.resolve()
            if pf_raw.is_absolute()
            else _resolve_relative_candidate(pf_raw, target_cwd, cwd)
        )
        if pf_resolved.is_file():
            try:
                prompt_text = pf_resolved.read_text(encoding="utf-8", errors="replace")[:262144]
            except OSError:
                pass

    role = parsed["role"]
    mode = parsed.get("mode")
    runner_cfg = _resolve_runner_config_for_gate(target_cwd, role, parsed.get("runner"))
    allow_git_mode = bool(runner_cfg.get("allow_git_mode", False))

    if mode == "git":
        if not allow_git_mode:
            return {
                "decision": "deny",
                "reason": (
                    f"Paddock Mode: git blocked for external runner (`allow_git_mode=false`); "
                    f"dispatch native `{role}` with `Mode: git`."
                ),
            }
        if prompt_text:
            git_err = _validate_git_mode(prompt_text)
            if git_err:
                return {"decision": "deny", "reason": git_err}

    branch = _git_branch(target_cwd, cwd)
    if branch in ("main", "master") and mode not in ("diagnose", "lookup"):
        return {
            "decision": "deny",
            "reason": (
                "Paddock branch-guard: external runners cannot execute on 'main'/'master' unless "
                "`--mode diagnose` or `--mode lookup` is passed; run inside a feature worktree via `--cwd .worktrees/<slug>`."
            ),
        }

    raw_plan_path = parsed.get("plan_path")
    doc_search_text = f"{prompt_text}\n{raw_cmd}"
    if raw_plan_path is not None:
        raw_plan_obj = Path(raw_plan_path).expanduser()
        check_plan_obj = raw_plan_obj if raw_plan_obj.is_absolute() else (target_cwd / raw_plan_obj)
        if _is_symlink_or_junction(raw_plan_obj) or _is_symlink_or_junction(check_plan_obj):
            return {
                "decision": "deny",
                "reason": f"Paddock runner-guard: refusing symlink or junction `--plan-path`: {raw_plan_path!r}.",
            }
        plan_file: Path | None = (
            raw_plan_obj.resolve()
            if raw_plan_obj.is_absolute()
            else _resolve_relative_candidate(raw_plan_obj, target_cwd, cwd)
        )
    else:
        plan_file = _resolve_doc_ref(cwd, doc_search_text, "plans", priority_base=target_cwd)

    if role == "planner":
        spec_file = _resolve_doc_ref(cwd, doc_search_text, "specs", priority_base=target_cwd)
        if spec_file is not None:
            if not spec_file.is_file():
                return {"decision": "deny", "reason": f"Paddock plan-gate: referenced spec does not exist: {spec_file}"}
            err = _check_approval_gate(spec_file, last_user_ts, "Approval Gate 1")
            if err:
                return {"decision": "deny", "reason": err}
        elif plan_file is not None:
            err = _validate_plan_file(plan_file, last_user_ts)
            if err:
                return {"decision": "deny", "reason": err}
        else:
            return {
                "decision": "deny",
                "reason": "Paddock plan-gate: planner requires an approved docs/specs/<file>.md (or existing plan).",
            }
    elif role == "builder":
        if plan_file is None:
            return {
                "decision": "deny",
                "reason": "Paddock plan-gate: builder requires an approved docs/plans/<file>.md via `--plan-path`.",
            }
        err = _validate_plan_file(plan_file, last_user_ts)
        if err:
            return {"decision": "deny", "reason": err}
    else:
        if plan_file is not None:
            err = _validate_plan_file(plan_file, last_user_ts)
            if err:
                return {"decision": "deny", "reason": err}
        elif mode is None:
            return {
                "decision": "deny",
                "reason": (
                    "Paddock plan-gate: runner.py requires `--plan-path docs/plans/<file>.md` (approved) "
                    "or `--mode quick|diagnose|lookup`."
                ),
            }

    return {"decision": "allow"}


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("PADDOCK_SOLO") == "1":
        return {"decision": "allow"}

    cwd = _resolve_cwd(payload)
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}

    if tool_name in ("edit_file", "write_file"):
        return _handle_branch_guard(cwd, args)

    last_user_ts = _last_user_input_ts(payload.get("transcriptPath"))
    if tool_name == "run_workflow":
        return _handle_run_workflow_gate(cwd, args, last_user_ts)
    if tool_name == "invoke_subagent":
        return _handle_invoke_subagent_gate(cwd, args, last_user_ts)
    if tool_name == "swarm":
        return _handle_swarm_gate(cwd, args, last_user_ts)
    if tool_name == "call_mcp_tool":
        return _handle_call_mcp_tool_gate(cwd, args, last_user_ts)
    if tool_name == "run_command":
        return _handle_run_command_gate(cwd, args, last_user_ts)

    return {"decision": "allow"}


def handle_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("PADDOCK_SOLO") == "1":
        return {"decision": "allow"}
    if payload.get("continuationActive"):
        return {"decision": "allow"}
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {"decision": "allow"}

    records = _read_transcript_lines(payload.get("transcriptPath"))
    if not records:
        return {"decision": "allow"}

    first = records[0]
    if first.get("type") == "USER_INPUT":
        return {"decision": "allow"}
    if first.get("type") != "SYSTEM_MESSAGE" or INJECTED_MARKER not in str(first.get("content") or ""):
        return {"decision": "allow"}

    last_reply = ""
    for rec in reversed(records):
        if rec.get("type") == "PLANNER_RESPONSE" and isinstance(rec.get("content"), str):
            last_reply = rec["content"]
            break

    if "## Evidence" not in last_reply or "## Unverified" not in last_reply:
        return {
            "decision": "continue",
            "reason": (
                "Paddock evidence-check: standalone Paddock subagents must end with "
                "`## Evidence` and `## Unverified` sections reporting observed-this-session proof."
            ),
        }
    return {"decision": "allow"}


def process_event(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    if event == "SessionStart":
        return handle_session_start(payload)
    if event == "PreToolUse":
        return handle_pre_tool_use(payload)
    if event == "Stop":
        return handle_stop(payload)
    return {}


def main(argv: list[str] | None = None) -> int:
    cli_args = argv if argv is not None else sys.argv[1:]
    fallback_event = cli_args[0] if cli_args else "unknown"
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event = str(payload.get("hookEventName") or fallback_event)
        response = process_event(event, payload)
    except Exception as exc:
        print(f"[paddock agy_hooks fail-open] {exc}", file=sys.stderr)
        response = default_response(fallback_event)

    sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
