# /// script
# requires-python = ">=3.12"
# ///
"""Claude Code lifecycle hook handler for Paddock."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any


def _import_core_module(module_name: str, repo_subdir: Path):
    """Import a Paddock core module from repo `core/` (in checkout) or sibling `paddock_core/`."""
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
except Exception as exc:
    print(f"[paddock claude_hooks fail-open] models import failed: {exc}", file=sys.stderr)
    models = None

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SEARCH_TOOLS = {"Grep", "Glob", "WebFetch", "WebSearch"}
CLAUDE_ROLES: tuple[str, ...] = ("generalist", "implementer", "ui", "planner", "builder", "verifier")
PADDOCK_ROLES = set(CLAUDE_ROLES)
DEFAULT_CLAUDE_MODELS: dict[str, dict[str, str]] = {
    "generalist": {"model": "haiku", "effort": "medium"},
    "implementer": {"model": "sonnet", "effort": "medium"},
    "ui": {"model": "sonnet", "effort": "medium"},
    "planner": {"model": "sonnet", "effort": "medium"},
    "builder": {"model": "sonnet", "effort": "medium"},
    "verifier": {"model": "sonnet", "effort": "medium"},
}
CLAUDE_MODEL_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{1,63}\Z")
CLAUDE_EFFORTS = frozenset({"low", "medium", "high"})

SPEC_REF_RE = re.compile(r"docs[/\\]specs[/\\]([A-Za-z0-9._-]+\.md)")
PLAN_REF_RE = re.compile(r"docs[/\\]plans[/\\]([A-Za-z0-9._-]+\.md)")
PATH_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])([A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.*-]+)+)")
MODE_RE = re.compile(r"\bMode:\s*(quick|diagnose|git|lookup)\b", re.IGNORECASE)
VERDICT_LINE_RE = re.compile(r"(?m)^\s*(PASS|FAIL:\s*(?:impl|plan|spec|env))\s*$")
WORKTREE_MCP_TOOL_RE = re.compile(r"\Amcp__.*paddock-worktree__(worktree_create|worktree_list|worktree_remove)\Z")

RUNNER_WORD_RE = re.compile(r'(?:^|[\s/\\"\'])runner\.py(?=$|[\s"\'])')
PYTHON_EXE_RE = re.compile(r"\A(?:python(?:\d+(?:\.\d+)*)?|py)\Z")
VALID_RUNNER_MODES = frozenset({"quick", "diagnose", "git", "lookup"})
VALID_PLATFORMS = frozenset({"antigravity", "claude", "codex", "copilot", "pi"})
SHELL_CHAIN_TOKENS = frozenset({";", "&&", "||", "&"})
SHELL_WRAPPERS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "pwsh", "powershell", "cmd"})
DRIVE_ONLY_RE = re.compile(r"\A(?:[A-Za-z]:[\\/]?|/+)\Z")
ENV_ASSIGN_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*=.*\Z")
WIN_BACKSLASH_PATH_RE = re.compile(r"\A(?:[A-Za-z]:\\|\\\\|\.\\|\.\.\\)")
PLAN_FILES_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?Files:(?:\*\*)?\s*(.+)$", re.MULTILINE)

ORCHESTRATOR_RULES = (
    "PADDOCK ORCHESTRATOR RULES:\n"
    "- Keep main session pure: clarify, write specs, review plans, judge escalations.\n"
    "- Bugs always start with implementer (`Mode: diagnose`) before fixing.\n"
    "- Stop for User Approval Gate 1 after writing spec and Gate 2 after reviewing plan.\n"
    "- Route git writes through implementer (`Mode: git`) with intent only."
)
VERIFY_RULES = (
    "PADDOCK VERIFY RULES:\n"
    "- Cite observed-this-session evidence only (`command + output`, `file:line`, `URL + quote`).\n"
    "- End with `## Evidence` and `## Unverified` sections.\n"
    "- Verifier must emit exactly one verdict line: PASS | FAIL: impl | FAIL: plan | FAIL: spec | FAIL: env."
)


def _state_dir() -> Path:
    plugin_data = os.environ.get("CLAUDE_PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data).expanduser().resolve()
    return memory.paddock_home() / "claude-state"


def _read_json_state(filename: str) -> dict[str, Any]:
    path = _state_dir() / filename
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_json_state(filename: str, data: dict[str, Any]) -> None:
    path = _state_dir() / filename
    memory.atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _ask(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    }


def _allow_with_context(context: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "additionalContext": context,
        }
    }


def _is_under(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _is_exempt_doc(path: Path, repo_root: Path) -> bool:
    try:
        rel = path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix().replace("\\", "/")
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
    pat = SPEC_REF_RE if kind == "specs" else PLAN_REF_RE
    m = pat.search(text)
    if not m:
        return None
    rel = Path("docs") / kind / m.group(1)
    return _resolve_relative_candidate(rel, cwd, priority_base)


def _last_prompt_ts(session_id: str | None) -> float | None:
    prompts = _read_json_state("prompts.json")
    entry = prompts.get(session_id) if session_id and session_id in prompts else prompts.get("_latest")
    if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)):
        return float(entry["ts"])
    return None


def _check_approval_gate(file_path: Path, prompt_ts: float | None, gate_label: str) -> str | None:
    if prompt_ts is None:
        return None
    try:
        mtime = file_path.stat().st_mtime
    except OSError:
        return None
    if mtime > prompt_ts + 1.0:
        return (
            f"Paddock {gate_label}: '{file_path.name}' was edited after the latest user prompt. "
            "Stop and request explicit user approval first."
        )
    return None


def _validate_plan_gate(plan_file: Path, prompt_ts: float | None) -> str | None:
    """Validate plan existence, required task fields (`Agent:`, `Files:`), and Approval Gate 2."""
    if not plan_file.is_file():
        return f"Paddock plan-gate: plan not found: {plan_file}"
    text = plan_file.read_text(encoding="utf-8", errors="replace")
    if "Agent:" not in text or "Files:" not in text:
        return f"Paddock plan-gate: plan '{plan_file.name}' must include 'Agent:' and 'Files:'."
    return _check_approval_gate(plan_file, prompt_ts, "Approval Gate 2")


def _validate_git_mode(prompt: str) -> str | None:
    if "--tags" in prompt or "--follow-tags" in prompt:
        return "Paddock Mode: git forbids pushing tags (--tags / --follow-tags)."
    if re.search(r"\bbranch\s+-D\b", prompt) or re.search(r"worktree\s+remove\s+.*--force", prompt):
        return "Paddock Mode: git forbids force-deleting branches/worktrees without user confirmation."
    if re.search(r"\bgit\s+commit\b[^\n]*\s-m\b", prompt) or re.search(r"\bcommit\s+-m\s+['\"]", prompt):
        return "Paddock Mode: git requires intent only; never dictate literal commit messages."
    return None


def _normalize_role(subagent_type: str) -> str:
    return subagent_type.split(":")[-1].strip().lower()


def _is_symlink_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _strip_yaml_inline_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.rstrip()


def _unquote_yaml_scalar(raw: str) -> str:
    val = _strip_yaml_inline_comment(raw).strip()
    if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
        inner = val[1:-1]
        if val[0] == "'":
            return inner.replace("''", "'")
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return val


def _static_claude_agents_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "agents"


def _read_static_claude_agent_model(role: str) -> dict[str, str]:
    """Safely read static `model` and `effort` from `agents/<role>.md` frontmatter."""
    fallback = dict(DEFAULT_CLAUDE_MODELS.get(role, {"model": "sonnet", "effort": "medium"}))
    agents_dir = _static_claude_agents_dir()
    try:
        if _is_symlink_or_junction(agents_dir) or not agents_dir.is_dir():
            return fallback
        resolved_dir = agents_dir.resolve()
        agent_file = agents_dir / f"{role}.md"
        if _is_symlink_or_junction(agent_file) or not agent_file.is_file():
            return fallback
        resolved_file = agent_file.resolve()
        if resolved_file.parent != resolved_dir or resolved_file.name != f"{role}.md":
            print(
                f"[paddock claude_hooks fail-open] unsafe agent profile path: {agent_file}",
                file=sys.stderr,
            )
            return fallback

        text = resolved_file.read_text(encoding="utf-8", errors="replace")
        normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        if not lines or lines[0].strip() != "---":
            return fallback
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is None:
            return fallback

        parsed_model: str | None = None
        parsed_effort: str | None = None
        for raw_line in lines[1:end_idx]:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#") or raw_line.startswith((" ", "\t")):
                continue
            if ":" not in stripped:
                continue
            key, rest = stripped.split(":", 1)
            key = key.strip()
            if key == "model":
                parsed_model = _unquote_yaml_scalar(rest)
            elif key == "effort":
                parsed_effort = _unquote_yaml_scalar(rest)

        if parsed_model:
            if models is not None:
                clean_model, _ = models.validate_model_id("claude", parsed_model, None)
            elif CLAUDE_MODEL_RE.fullmatch(parsed_model):
                clean_model = parsed_model
            else:
                raise ValueError(f"Invalid static claude model {parsed_model!r}")
            fallback["model"] = clean_model
        if parsed_effort:
            if models is not None:
                fallback["effort"] = models.validate_effort(parsed_effort)
            elif parsed_effort in CLAUDE_EFFORTS:
                fallback["effort"] = parsed_effort
            else:
                raise ValueError(f"Invalid static claude effort {parsed_effort!r}")
    except Exception as exc:
        print(
            f"[paddock claude_hooks fail-open] ignoring invalid static profile for {role}: {exc}",
            file=sys.stderr,
        )
    return fallback


def _runner_script_path() -> Path:
    here = Path(__file__).resolve().parent
    paddock_core_runner = here / "paddock_core" / "runner.py"
    if paddock_core_runner.is_file():
        return paddock_core_runner
    if len(here.parents) >= 3:
        repo_runner = here.parents[2] / "core" / "config" / "runner.py"
        if repo_runner.is_file():
            return repo_runner
    return paddock_core_runner


def _runner_dispatch_hint(
    role: str,
    runner_name: str,
    *,
    cwd_hint: str = "<worktree>",
    mode: str | None = None,
    plan_ref: str | None = None,
) -> str:
    script_str = _runner_script_path().as_posix()
    target_arg = f"--plan-path {plan_ref}" if plan_ref else f"--mode {mode or 'quick'}"
    cmd = (
        f'uv run --no-project --script "{script_str}" '
        f"--platform claude --role {role} --runner {runner_name} "
        f'--cwd {cwd_hint} {target_arg} --prompt "<task>" --json'
    )
    if "paddock_core/runner.py" not in script_str:
        return f"{cmd} (plugin path: paddock_core/runner.py)"
    return cmd


def _compute_role_model_entry(
    role: str,
    cwd: Path,
    global_cfg: dict[str, Any] | None,
    project_cfg: dict[str, Any] | None,
    static_profile: dict[str, str],
) -> dict[str, Any]:
    fallback_def = DEFAULT_CLAUDE_MODELS.get(role, {"model": "sonnet", "effort": "medium"})
    entry: dict[str, Any] = {
        "model": fallback_def["model"],
        "effort": fallback_def["effort"],
        "runner": "native",
        "runner_config": None,
        "source": "default",
        "static_model": static_profile["model"],
        "static_effort": static_profile["effort"],
        "project_mismatch": False,
        "project_source": "default",
    }
    if models is None:
        return entry

    eff_res = models.resolve_role(
        "claude",
        role,
        cwd,
        global_cfg=global_cfg or {},
        project_cfg=project_cfg or {},
        _layers_loaded=True,
    )
    eff_model = str(eff_res.get("model") or fallback_def["model"])
    eff_effort = str(eff_res.get("effort") or fallback_def["effort"])
    eff_runner = str(eff_res.get("runner") or "native")
    raw_runner_cfg = eff_res.get("runner_config") if eff_runner != "native" else None
    eff_runner_cfg = copy.deepcopy(raw_runner_cfg) if isinstance(raw_runner_cfg, dict) else None
    eff_source = str(eff_res.get("source") or "default")

    entry["model"] = eff_model
    entry["effort"] = eff_effort
    entry["runner"] = eff_runner
    entry["runner_config"] = eff_runner_cfg
    entry["source"] = eff_source

    if project_cfg and eff_runner == "native":
        glob_res = models.resolve_role(
            "claude",
            role,
            cwd,
            global_cfg=global_cfg or {},
            project_cfg={},
            _layers_loaded=True,
        )
        glob_model = str(glob_res.get("model") or fallback_def["model"])
        glob_effort = str(glob_res.get("effort") or fallback_def["effort"])
        glob_runner = str(glob_res.get("runner") or "native")

        project_affected = eff_source.startswith("project-") or (
            (eff_runner, eff_model, eff_effort) != (glob_runner, glob_model, glob_effort)
        )
        differs_from_static = (eff_model, eff_effort) != (
            static_profile["model"],
            static_profile["effort"],
        )
        if project_affected and differs_from_static:
            entry["project_mismatch"] = True
            entry["project_source"] = (
                eff_source if eff_source.startswith("project-") else "project-config"
            )
    return entry


def _resolve_claude_model_state(
    cwd: Path,
    roles: tuple[str, ...] = CLAUDE_ROLES,
) -> dict[str, dict[str, Any]]:
    """Resolve effective Claude models, runners, and project-vs-static mismatches, failing open to balanced."""
    static_profiles = {role: _read_static_claude_agent_model(role) for role in roles}
    state: dict[str, dict[str, Any]] = {}
    for role in roles:
        fallback_def = DEFAULT_CLAUDE_MODELS.get(role, {"model": "sonnet", "effort": "medium"})
        static_profile = static_profiles[role]
        state[role] = {
            "model": fallback_def["model"],
            "effort": fallback_def["effort"],
            "runner": "native",
            "runner_config": None,
            "source": "default",
            "static_model": static_profile["model"],
            "static_effort": static_profile["effort"],
            "project_mismatch": False,
            "project_source": "default",
        }
    if models is None:
        return state
    try:
        global_cfg = models.load_config_layer("global", cwd)
        project_cfg = models.load_config_layer("project", cwd)
        for role in roles:
            state[role] = _compute_role_model_entry(
                role,
                cwd,
                global_cfg,
                project_cfg,
                static_profiles[role],
            )
    except Exception as exc:
        print(f"[paddock claude_hooks fail-open] models resolve failed: {exc}", file=sys.stderr)
    return state


def _format_session_models_section(cwd: Path) -> str:
    """Format Claude role `model/effort`, external runner bindings, and project-vs-static mismatch flags."""
    resolved = _resolve_claude_model_state(cwd)
    summary_parts: list[str] = []
    external_roles: list[tuple[str, dict[str, Any]]] = []
    for role in CLAUDE_ROLES:
        info = resolved[role]
        runner_name = str(info.get("runner") or "native")
        effort = info.get("effort") or "medium"
        if runner_name != "native":
            summary_parts.append(f"{role}=runner:{runner_name} ({info['model']}/{effort})")
            external_roles.append((role, info))
        else:
            summary_parts.append(f"{role}={info['model']}/{effort}")

    lines = ["### Paddock Claude Models", ", ".join(summary_parts)]
    if external_roles:
        runner_script = _runner_script_path().as_posix()
        lines.append("External CLI runner dispatch:")
        lines.append(
            f"- Dispatch bound role(s) via `uv run --no-project --script \"{runner_script}\" "
            "--platform claude --role <role> --cwd <worktree> "
            "[--plan-path <docs/plans/slug.md> | --mode <quick|diagnose|lookup>] "
            "--prompt <task> --json` (plugin path: `paddock_core/runner.py`) instead of native `Agent`."
        )
        for role, info in external_roles:
            cfg = info.get("runner_config") if isinstance(info.get("runner_config"), dict) else {}
            on_error = str(cfg.get("on_error") or "block")
            allow_git = bool(cfg.get("allow_git_mode", False))
            git_note = (
                "`Mode: git` allowed on external runner"
                if allow_git
                else "`Mode: git` routes to native `Agent` (`implementer`)"
            )
            lines.append(
                f"  - {role}: runner={info['runner']} ({info['model']}/{info['effort']}), "
                f"on_error={on_error}, allow_git_mode={'true' if allow_git else 'false'} ({git_note})"
            )
        lines.append(
            "- Feed external runner `WORKER_SCHEMA` outputs (`changed_files`, `evidence`, `log_path`) "
            "into native `verifier` for independent verification."
        )

    mismatches = [
        (role, resolved[role])
        for role in CLAUDE_ROLES
        if resolved[role].get("project_mismatch")
    ]
    if mismatches:
        lines.append("Project overrides differing from installed static frontmatter:")
        for role, info in mismatches:
            lines.append(
                f"- {role}: resolved {info['model']}/{info['effort']} ({info['project_source']}) "
                f"vs static frontmatter {info['static_model']}/{info['static_effort']} "
                f"(pass `model=\"{info['model']}\"` on `Agent` if supported; static profiles reflect global config)"
            )
    return "\n".join(lines)


def _project_model_mismatch_note(cwd: Path, role: str) -> str | None:
    """Return non-blocking context note if project models.json differs from static frontmatter."""
    info = _resolve_claude_model_state(cwd, roles=(role,)).get(role)
    if not info or info.get("runner", "native") != "native" or not info.get("project_mismatch"):
        return None
    eff_model = info["model"]
    eff_effort = info["effort"]
    static_model = info["static_model"]
    static_effort = info["static_effort"]
    source = info["project_source"]
    if eff_model != static_model:
        return (
            f"Paddock project model override for `{role}` ({source}): resolved `{eff_model}/{eff_effort}` "
            f"differs from static agent frontmatter `{static_model}/{static_effort}`. "
            f"Pass `model: \"{eff_model}\"` when calling `Agent` if supported; static profiles in "
            f"`agents/{role}.md` reflect global config rather than project `models.json`."
        )
    return (
        f"Paddock project effort override for `{role}` ({source}): resolved `{eff_model}/{eff_effort}` "
        f"differs from static agent frontmatter `{static_model}/{static_effort}`. "
        f"Pass `model: \"{eff_model}\"` when calling `Agent` if supported; note static profiles in "
        f"`agents/{role}.md` reflect global config (per-project `effort` overrides are not reflected in static frontmatter)."
    )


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


def _parse_runner_bash_command(command: str) -> dict[str, Any] | None:
    """Detect and parse `runner.py` invocations in Bash commands; fail closed on malformed args."""
    if (
        "runner.py" not in command
        and "core.config.runner" not in command
        and "paddock_core.runner" not in command
    ):
        return None

    try:
        posix_tokens = shlex.split(command, posix=True)
    except ValueError as exc:
        if _looks_like_runner_invocation_raw(command):
            return {"error": f"Paddock runner-guard: malformed runner.py command arguments ({exc})."}
        return None

    win_tokens: list[str] | None = None
    if os.name == "nt" and "\\" in command:
        try:
            win_tokens = [_strip_matching_quotes(t) for t in shlex.split(command, posix=False)]
        except ValueError:
            win_tokens = None

    loc = _locate_runner_invocation(posix_tokens)
    if loc is None and win_tokens is not None:
        loc = _locate_runner_invocation(win_tokens)
    if loc is None:
        return None
    if loc[0] == "error":
        return {"error": loc[1]}

    if any(tok in SHELL_CHAIN_TOKENS for tok in posix_tokens):
        return {"error": "Paddock runner-guard: invoke runner.py directly without shell command chaining."}

    args_start = int(loc[1])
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
    if role not in PADDOCK_ROLES:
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


def _extract_path_candidates(text: str) -> list[str]:
    paths: list[str] = []
    for match in PATH_TOKEN_RE.finditer(text):
        tok = match.group(1).replace("\\", "/").strip("`'\"),.;:")
        if tok and "://" not in tok:
            paths.append(tok)
    for line_match in PLAN_FILES_LINE_RE.finditer(text):
        for part in line_match.group(1).split(","):
            cleaned = part.strip().strip("`'\"").replace("\\", "/")
            if cleaned:
                paths.append(cleaned)
    return list(dict.fromkeys(paths))


def _select_runner_traps(
    target_cwd: Path,
    prompt_text: str,
    plan_file: Path | None,
) -> list[dict[str, Any]]:
    texts = [prompt_text]
    if plan_file is not None and plan_file.is_file():
        texts.append(plan_file.read_text(encoding="utf-8", errors="replace"))
    paths = _extract_path_candidates("\n".join(t for t in texts if t))
    if paths:
        return list(memory.select(target_cwd, paths=paths, traps_only=True).get("entries", []))
    all_traps = list(memory.select(target_cwd, traps_only=True).get("entries", []))
    return [t for t in all_traps if not (t.get("metadata") or {}).get("paths")]


def _handle_bash_runner(payload: dict[str, Any], cwd: Path, command: str) -> dict[str, Any]:
    parsed = _parse_runner_bash_command(command)
    if parsed is None:
        return {}
    if "error" in parsed:
        return _deny(parsed["error"])

    raw_cwd = parsed.get("cwd")
    if raw_cwd is not None:
        if DRIVE_ONLY_RE.fullmatch(raw_cwd.strip()):
            return _deny(f"Paddock runner-guard: refusing bare root as `--cwd`: {raw_cwd!r}.")
        raw_cwd_path = Path(raw_cwd).expanduser()
        check_cwd_path = raw_cwd_path if raw_cwd_path.is_absolute() else (cwd / raw_cwd_path)
        if _is_symlink_or_junction(raw_cwd_path) or _is_symlink_or_junction(check_cwd_path):
            return _deny(f"Paddock runner-guard: refusing symlink or junction `--cwd`: {raw_cwd!r}.")
        target_cwd = _resolve_dir_arg(raw_cwd, cwd)
        if target_cwd is None or target_cwd == target_cwd.parent or len(target_cwd.parts) <= 1:
            return _deny(f"Paddock runner-guard: invalid `--cwd`: {raw_cwd!r}.")
        if not target_cwd.is_dir():
            return _deny(f"Paddock runner-guard: `--cwd` directory does not exist: {target_cwd}")
    else:
        target_cwd = cwd

    role = parsed["role"]
    role_info = _resolve_claude_model_state(target_cwd, roles=(role,)).get(role, {})
    bound_runner = str(role_info.get("runner") or "native")
    if bound_runner == "native":
        return _deny(
            f"Paddock runner-guard: role `{role}` is configured as `native` (not an external runner); "
            "use native `Agent` instead of `runner.py`."
        )

    explicit_runner = parsed.get("runner")
    if explicit_runner is not None:
        clean_explicit = explicit_runner.strip()
        if clean_explicit == "native" or clean_explicit != bound_runner:
            return _deny(
                f"Paddock runner-guard: `--runner {clean_explicit}` does not match role `{role}` "
                f"bound external runner `{bound_runner}`."
            )

    prompt_text = str(parsed.get("prompt") or "")
    raw_prompt_file = parsed.get("prompt_file")
    if raw_prompt_file is not None:
        pf_raw = Path(raw_prompt_file).expanduser()
        pf_check = pf_raw if pf_raw.is_absolute() else (target_cwd / pf_raw)
        if _is_symlink_or_junction(pf_raw) or _is_symlink_or_junction(pf_check):
            return _deny(f"Paddock runner-guard: refusing symlink or junction `--prompt-file`: {raw_prompt_file!r}.")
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

    runner_cfg = role_info.get("runner_config") if isinstance(role_info.get("runner_config"), dict) else {}
    allow_git_mode = bool(runner_cfg.get("allow_git_mode", False))
    mode = parsed.get("mode")
    if mode == "git":
        if not allow_git_mode:
            return _deny(
                f"Paddock Mode: git blocked for external runner `{bound_runner}` (`allow_git_mode=false`); "
                "dispatch native `Agent` `implementer` with `Mode: git`."
            )
        if prompt_text:
            git_err = _validate_git_mode(prompt_text)
            if git_err:
                return _deny(git_err)

    branch = _git_branch(target_cwd, cwd)
    if branch in ("main", "master") and mode not in ("diagnose", "lookup"):
        return _deny(
            "Paddock branch-guard: external runners cannot execute on 'main'/'master' unless "
            "`--mode diagnose` or `--mode lookup` is passed; run inside a feature worktree via `--cwd .worktrees/<slug>`."
        )

    raw_plan_path = parsed.get("plan_path")
    plan_file: Path | None = None
    doc_search_text = f"{prompt_text}\n{command}"
    if raw_plan_path is not None:
        raw_plan_obj = Path(raw_plan_path).expanduser()
        check_plan_obj = raw_plan_obj if raw_plan_obj.is_absolute() else (target_cwd / raw_plan_obj)
        if _is_symlink_or_junction(raw_plan_obj) or _is_symlink_or_junction(check_plan_obj):
            return _deny(f"Paddock runner-guard: refusing symlink or junction `--plan-path`: {raw_plan_path!r}.")
        plan_file = (
            raw_plan_obj.resolve()
            if raw_plan_obj.is_absolute()
            else _resolve_relative_candidate(raw_plan_obj, target_cwd, cwd)
        )
    else:
        plan_file = _resolve_doc_ref(cwd, doc_search_text, "plans", priority_base=target_cwd)

    prompt_ts = _last_prompt_ts(payload.get("session_id"))
    if role == "builder":
        if plan_file is None:
            return _deny("Paddock plan-gate: builder requires an approved docs/plans/<file>.md via `--plan-path`.")
        err = _validate_plan_gate(plan_file, prompt_ts)
        if err:
            return _deny(err)
    elif role == "planner":
        spec_file = _resolve_doc_ref(cwd, doc_search_text, "specs", priority_base=target_cwd)
        if spec_file is not None:
            if not spec_file.is_file():
                return _deny(f"Paddock plan-gate: spec not found: {spec_file}")
            err = _check_approval_gate(spec_file, prompt_ts, "Approval Gate 1")
            if err:
                return _deny(err)
        elif plan_file is not None:
            err = _validate_plan_gate(plan_file, prompt_ts)
            if err:
                return _deny(err)
        else:
            return _deny(
                "Paddock plan-gate: planner requires an approved docs/specs/<file>.md (or existing plan)."
            )
    else:
        if plan_file is not None:
            err = _validate_plan_gate(plan_file, prompt_ts)
            if err:
                return _deny(err)
        elif mode is None:
            return _deny(
                "Paddock plan-gate: runner.py requires `--plan-path docs/plans/<file>.md` (approved) "
                "or `--mode quick|diagnose|lookup`."
            )

    traps = _select_runner_traps(target_cwd, prompt_text, plan_file)
    if traps:
        lines = ["Matched Paddock traps for runner task:"]
        for entry in traps[:4]:
            lines.append(
                f"- [[{entry['name']}]]: {entry['description']}\n{entry.get('body', '').strip()[:500]}"
            )
        return _allow_with_context("\n".join(lines))
    return {}


def handle_pre_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("PADDOCK_SOLO") == "1":
        return {}

    cwd = Path(str(payload.get("cwd") or ".")).expanduser().resolve()
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    is_subagent = bool(payload.get("agent_id"))

    if tool_name in SEARCH_TOOLS:
        if not is_subagent:
            return _deny(
                f"Paddock search-guard: main session cannot invoke {tool_name}; "
                "delegate to `generalist` with `Mode: lookup`."
            )
        return {}

    if tool_name in EDIT_TOOLS:
        raw_path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if not raw_path.strip():
            return {}
        p = Path(raw_path)
        target = p.resolve() if p.is_absolute() else (cwd / p).resolve()
        repo_root = memory.resolve_repo_root(cwd)
        exempt = _is_under(target, memory.paddock_home()) or _is_exempt_doc(target, repo_root)

        if not is_subagent and not exempt:
            return _deny(
                "Paddock guard: main session cannot edit code directly outside specs/plans/memory; "
                "dispatch a worker or builder."
            )

        if is_subagent and not exempt:
            branch = _git_branch(target, cwd)
            if branch in ("main", "master"):
                return _deny(
                    "Paddock branch-guard: subagents cannot edit code directly on 'main'/'master'; "
                    "work inside a feature branch / .worktrees/<slug>."
                )

        if is_subagent:
            sel = memory.select(cwd, paths=[str(target)], traps_only=True)
            entries = sel.get("entries", [])
            if entries:
                lines = ["Matched Paddock traps for edited file:"]
                for e in entries[:4]:
                    lines.append(f"- [[{e['name']}]]: {e['description']}\n{e.get('body', '').strip()[:500]}")
                return _allow_with_context("\n".join(lines))
        return {}

    mcp_match = WORKTREE_MCP_TOOL_RE.fullmatch(tool_name)
    if mcp_match:
        mcp_tool = mcp_match.group(1)
        if mcp_tool == "worktree_list":
            return {}
        if mcp_tool == "worktree_create":
            raw_plan = tool_input.get("plan_path")
            if isinstance(raw_plan, str) and raw_plan.strip():
                arg_cwd = _resolve_dir_arg(tool_input.get("cwd"), cwd)
                p = Path(raw_plan.strip())
                plan_file = p.resolve() if p.is_absolute() else _resolve_relative_candidate(p, cwd, arg_cwd)
                prompt_ts = _last_prompt_ts(payload.get("session_id"))
                err = _validate_plan_gate(plan_file, prompt_ts)
                if err:
                    return _deny(err)
            return {}
        if mcp_tool == "worktree_remove":
            slug = str(tool_input.get("slug") or "").strip()
            delete_branch = bool(tool_input.get("delete_branch", False))
            return _ask(
                f"Confirm removing worktree '.worktrees/{slug}' "
                f"(delete_branch={delete_branch}). Non-force only."
            )

    if tool_name == "Bash":
        if is_subagent:
            return {}
        raw_command = tool_input.get("command")
        if not isinstance(raw_command, str) or not raw_command.strip():
            return {}
        return _handle_bash_runner(payload, cwd, raw_command)

    if tool_name == "Agent":
        subagent_type = str(tool_input.get("subagent_type") or "")
        role = _normalize_role(subagent_type)
        if role not in PADDOCK_ROLES:
            return {}

        prompt = str(tool_input.get("prompt") or "")
        prompt_ts = _last_prompt_ts(payload.get("session_id"))
        mode_match: re.Match[str] | None = None
        plan_file: Path | None = None

        if role == "planner":
            spec_file = _resolve_doc_ref(cwd, prompt, "specs")
            plan_file = _resolve_doc_ref(cwd, prompt, "plans")
            if spec_file is not None:
                if not spec_file.is_file():
                    return _deny(f"Paddock plan-gate: spec not found: {spec_file}")
                err = _check_approval_gate(spec_file, prompt_ts, "Approval Gate 1")
                if err:
                    return _deny(err)
            elif plan_file is None or not plan_file.is_file():
                return _deny("Paddock plan-gate: planner requires an approved docs/specs/<file>.md (or existing plan).")
        elif role == "builder":
            plan_file = _resolve_doc_ref(cwd, prompt, "plans")
            if plan_file is None:
                return _deny("Paddock plan-gate: builder requires a named existing docs/plans/<file>.md.")
            err = _validate_plan_gate(plan_file, prompt_ts)
            if err:
                return _deny(err)
        else:
            mode_match = MODE_RE.search(prompt)
            plan_file = _resolve_doc_ref(cwd, prompt, "plans")
            if not mode_match and plan_file is None:
                return _deny(
                    "Paddock plan-gate: specify 'Mode: quick|diagnose|git|lookup' "
                    "or reference an approved docs/plans/<file>.md."
                )
            if plan_file is not None and not mode_match:
                err = _validate_plan_gate(plan_file, prompt_ts)
                if err:
                    return _deny(err)
            if mode_match and mode_match.group(1).lower() == "git":
                git_err = _validate_git_mode(prompt)
                if git_err:
                    return _deny(git_err)

        role_info = _resolve_claude_model_state(cwd, roles=(role,)).get(role, {})
        runner_name = str(role_info.get("runner") or "native")
        if runner_name != "native":
            runner_cfg = (
                role_info.get("runner_config")
                if isinstance(role_info.get("runner_config"), dict)
                else {}
            )
            allow_git_mode = bool(runner_cfg.get("allow_git_mode", False))
            on_error = str(runner_cfg.get("on_error") or "block")
            is_git_mode = bool(mode_match and mode_match.group(1).lower() == "git")
            if is_git_mode and not allow_git_mode:
                return {}

            mode_arg = mode_match.group(1).lower() if mode_match else None
            plan_ref_match = PLAN_REF_RE.search(prompt)
            plan_ref = f"docs/plans/{plan_ref_match.group(1)}" if plan_ref_match else None
            hint = _runner_dispatch_hint(role, runner_name, mode=mode_arg, plan_ref=plan_ref)
            if on_error == "fallback_native":
                return _allow_with_context(
                    f"Paddock external-runner notice: role `{role}` is bound to `{runner_name}` "
                    f"({role_info.get('model')}/{role_info.get('effort')}, on_error=fallback_native). "
                    f"Prefer `{hint}` unless falling back after an external runner failure; "
                    f"native `Agent` uses fallback profile `{role_info.get('static_model')}/{role_info.get('static_effort')}`."
                )
            return _deny(
                f"Paddock external-runner: role `{role}` is bound to external runner `{runner_name}` "
                f"({role_info.get('model')}/{role_info.get('effort')}, on_error={on_error}); "
                f"native `Agent` is blocked to avoid spending Anthropic quota. Dispatch via `{hint}`."
            )

        context_parts: list[str] = []
        mismatch_note = _project_model_mismatch_note(cwd, role)
        if mismatch_note:
            context_parts.append(mismatch_note)
        if context_parts:
            return _allow_with_context("\n\n".join(context_parts))
        return {}

    return {}


def handle_post_tool_use(payload: dict[str, Any]) -> dict[str, Any]:
    cwd = Path(str(payload.get("cwd") or ".")).expanduser().resolve()
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    raw_path = str(tool_input.get("file_path") or "")
    if not raw_path:
        return {}
    norm = raw_path.replace("\\", "/")
    if "docs/plans/" in norm and norm.endswith(".md"):
        plans = _read_json_state("plans.json")
        sid = str(payload.get("session_id") or "_latest")
        recorded = plans.get(sid) if isinstance(plans.get(sid), list) else []
        resolved = str((Path(raw_path) if Path(raw_path).is_absolute() else cwd / raw_path).resolve())
        if resolved not in recorded:
            recorded.append(resolved)
        plans[sid] = recorded
        _write_json_state("plans.json", plans)
    return {}


def handle_user_prompt_submit(payload: dict[str, Any]) -> dict[str, Any]:
    prompts = _read_json_state("prompts.json")
    now = time.time()
    sid = payload.get("session_id")
    rec = {"ts": now}
    if isinstance(sid, str) and sid:
        prompts[sid] = rec
    prompts["_latest"] = rec
    _write_json_state("prompts.json", prompts)
    return {}


def handle_session_start(payload: dict[str, Any]) -> dict[str, Any]:
    cwd = Path(str(payload.get("cwd") or ".")).expanduser().resolve()
    idx = memory.index(cwd)
    stale_res = memory.stale(cwd)

    sections = [ORCHESTRATOR_RULES]
    for layer in ("project", "user"):
        mfile = memory.layer_dir(cwd, layer) / "MEMORY.md"
        if mfile.is_file():
            content = mfile.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                sections.append(f"### Paddock {layer.capitalize()} Memory\n{content}")

    if stale_res.get("entries"):
        sections.append(
            "### Stale Memory Reminders\n"
            + "\n".join(f"- [[{e['name']}]] (stale_after={e['stale_after']})" for e in stale_res["entries"][:10])
        )
    if idx.get("notices"):
        sections.append("### Memory Notices\n" + "\n".join(f"- {n}" for n in idx["notices"]))
    if idx.get("problems"):
        capped = memory.format_problems_capped(idx["problems"], limit=3000)
        if capped:
            sections.append(f"### Memory Validation Problems\n{capped}")

    sections.append(_format_session_models_section(cwd))

    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": "\n\n".join(sections),
        }
    }


def handle_subagent_start(payload: dict[str, Any]) -> dict[str, Any]:
    cwd = Path(str(payload.get("cwd") or ".")).expanduser().resolve()
    traps = memory.select(cwd, traps_only=True).get("entries", [])
    parts = [VERIFY_RULES]
    if traps:
        parts.append(
            "Active Paddock Traps:\n"
            + "\n".join(f"- [[{t['name']}]] ({t['layer']}): {t['description']}" for t in traps[:8])
        )
    return {
        "hookSpecificOutput": {
            "hookEventName": "SubagentStart",
            "additionalContext": "\n\n".join(parts),
        }
    }


def _extract_last_assistant_message(payload: dict[str, Any]) -> str:
    direct = payload.get("last_assistant_message")
    if isinstance(direct, str) and direct.strip():
        return direct

    tpath = payload.get("agent_transcript_path") or payload.get("transcript_path")
    if not tpath or not Path(str(tpath)).is_file():
        return ""
    last_text = ""
    for line in Path(str(tpath)).read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
            if msg.get("role") == "assistant" or obj.get("type") == "assistant":
                content = msg.get("content")
                if isinstance(content, str):
                    last_text = content
                elif isinstance(content, list):
                    texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
                    if texts:
                        last_text = "\n".join(texts)
    return last_text


def handle_subagent_stop(payload: dict[str, Any]) -> dict[str, Any]:
    if os.environ.get("PADDOCK_SOLO") == "1":
        return {}
    if payload.get("stop_hook_active"):
        return {}

    text = _extract_last_assistant_message(payload)
    if not text.strip():
        return {}

    missing = [sec for sec in ("## Evidence", "## Unverified") if sec not in text]
    if missing:
        return {
            "decision": "block",
            "reason": f"Paddock evidence-check: missing required section(s): {', '.join(missing)}.",
        }

    agent_type = _normalize_role(str(payload.get("agent_type") or ""))
    if agent_type == "verifier":
        verdicts = VERDICT_LINE_RE.findall(text)
        if len(verdicts) != 1:
            return {
                "decision": "block",
                "reason": (
                    f"Paddock evidence-check: verifier must emit exactly one verdict line "
                    f"(found {len(verdicts)})."
                ),
            }
    return {}


EVENT_HANDLERS = {
    "pre-tool-use": handle_pre_tool_use,
    "PreToolUse": handle_pre_tool_use,
    "post-tool-use": handle_post_tool_use,
    "PostToolUse": handle_post_tool_use,
    "user-prompt-submit": handle_user_prompt_submit,
    "UserPromptSubmit": handle_user_prompt_submit,
    "session-start": handle_session_start,
    "SessionStart": handle_session_start,
    "subagent-start": handle_subagent_start,
    "SubagentStart": handle_subagent_start,
    "subagent-stop": handle_subagent_stop,
    "SubagentStop": handle_subagent_stop,
}


def main(argv: list[str] | None = None) -> int:
    cli_args = argv if argv is not None else sys.argv[1:]
    event = cli_args[0] if cli_args else ""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        ev = str(event or payload.get("hook_event_name") or "")
        handler = EVENT_HANDLERS.get(ev)
        response = handler(payload) if handler else {}
    except Exception as exc:
        print(f"[paddock claude_hooks fail-open] {exc}", file=sys.stderr)
        response = {}

    sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
