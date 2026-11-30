# Implementation Plan: Optional External CLI Role Runners for Paddock

Date: 2026-11-30
Spec: [docs/specs/external-cli-runners.md](../specs/external-cli-runners.md)
Target Branch: `feat/external-cli-runners` (worktree `.worktrees/external-cli-runners` off `main`)

---

## Execution Rules & Hard Constraints

- **Worktree isolation before source edits:** Main checkout is currently on `main`. After Gate 2 approval, create or reuse `.worktrees/external-cli-runners` on branch `feat/external-cli-runners` via `paddock_paddock-worktree` (`worktree_create`, passing `plan_path="docs/plans/external-cli-runners.md"`) and run `build_plan.py` with `Args.worktree` pointing to that worktree so `branch-guard` never blocks edits.
- **Current HEAD baseline verified:** `core/config/models.py` currently uses `SCHEMA_VERSION = 1` with `global` and `project` scopes only (no `session` scope exists on `main`), and `scripts/sync.py` distributes `core/config/{models,agents}.py` flat into `platforms/{antigravity,claude}/scripts/paddock_core/`. This plan integrates directly on top of that layout.
- **Zero third-party runtime dependencies:** All code in `core/` and `paddock/` must use Python 3.12+ standard library only (`# /// script` / `# requires-python = ">=3.12"`).
- **Antigravity workflow constraint:** `platforms/antigravity/workflows/build_plan.py` is compiled dynamically without `__file__` (enforced by `tests/test_agy_workflow.py`); never introduce `__file__` into `build_plan.py`.
- **Execution & secret safety:** Always execute external CLIs via `argv` lists with `shell=False`; never persist raw API keys in `models.json`; redact `api_key_env` and `extra_env_passthrough` values from logs, `evidence`, and JSON outputs; preserve `generalist` as shell-free (`disallowed: [shell, delegate]`).
- **Windows sandbox note:** `python scripts/sync.py --check` and `python -m pytest -q` run inside the Windows sandbox; `uv` commands (`uv build --wheel`) and live external `dsh` invocations requiring `~/.dsh` or real `SVISOR_API_KEY` require running outside sandbox (`BypassSandbox: true` or temp `OUT_DIR`/`DSH_HOME`).

---

### Task 1 — Upgrade `core/config/models.py` to `schema_version: 2` with Runners & CLI Subcommands

- **Agent:** `paddock-implementer`
- **Files:** `core/config/models.py`
- **Scope:**
  - Support `SUPPORTED_SCHEMA_VERSIONS = (1, 2)` in `core/config/models.py`:
    - Keep `default_config()` at `schema_version: 1` (without `"runners"`) so existing `schema_version: 1` behavior stays unchanged when no external runners are configured.
    - Add `"runners"` to `ALLOWED_CONFIG_KEYS`. Reject `"runners"` or override `"runner"` keys inside `schema_version: 1` configs during `validate_config()`. Automatically set `cfg["schema_version"] = 2` on writes from `runner_add` and non-native `set_override(..., runner=...)`.
  - Add strict `runners.<name>` validation:
    - Validate runner names against `^[a-z0-9][a-z0-9._-]{1,63}$` and explicitly reject `"native"`.
    - Restrict allowed runner fields to `{"adapter", "binary", "profile", "api_key_env", "extra_env_passthrough", "timeout_seconds", "on_error", "allow_git_mode"}` (explicitly rejecting unsupported v1 adapters and reserved post-v1 fields such as `"provider"` or `"argv_template"`).
    - `adapter`: required `"dsh"` in v1 (`SUPPORTED_RUNNER_ADAPTERS = ("dsh",)`).
    - `binary`: optional string (default `"dsh"`). Accept bare executable names without `UNSAFE_MODEL_CHARS` or `..`, or absolute paths (`Path(val).is_absolute()`) without shell metacharacters (`\n\r\t\0'"$`!;|&<>(){}[]#,*?~`, extra `:`) or `..` traversal segments; reject relative paths containing `/` or `\`.
    - `profile`: optional string (default `"headless"`), rejecting `UNSAFE_MODEL_CHARS` and `..`.
    - `api_key_env` and `extra_env_passthrough`: validate each env var name against `^[A-Z_][A-Z0-9_]{0,63}$`, explicitly rejecting values resembling raw tokens (e.g., `sk-...`, `Bearer ...`, hyphens, whitespace, `=`).
    - `timeout_seconds`: integer (reject `bool`), clamped to `[30, 3600]` (default `600`).
    - `on_error`: `"block"` (default) or `"fallback_native"`.
    - `allow_git_mode`: boolean (default `False`).
  - Extend `overrides.<platform>.<role>` to allow optional `"runner"` (`"native"` or valid runner name):
    - Allow override entries with any non-empty subset of `{"runner", "model", "effort"}`.
    - When `runner` is non-native, validate `model` with `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$` (still rejecting `UNSAFE_MODEL_CHARS`, `..`, multi-slash, leading `-`) while keeping native `validate_model_id()` rules unchanged.
    - Support project override `{"runner": "native"}` to opt a role back to native tier resolution without inheriting a global runner's external model.
  - Add `resolve_runners(cwd, *, global_cfg=None, project_cfg=None, home=None)` (project `runners` override global `runners` by name) and update `resolve_role()` / `resolve_all()` to return `"runner"` (`"native"` or `<runner-name>`) on every role entry, `"runner_config"` when non-native, `"runners"` in `resolve_all()`, and effective `schema_version` (`2` if either active layer uses `2`, else `1`).
  - Implement `runner_add`, `runner_remove` (failing if referenced by overrides in target scope — or project overrides for `cwd` when removing global without project shadow — unless `force=True`), `runner_list`, and `test_runner` (lazy-importing sibling/repo `runner.py` via `_import_runner()`, mirroring `_import_agents()`).
  - Add CLI subcommands matching Spec Section 5:
    - `runner-add <name> [--adapter dsh] [--binary <path>] [--profile <name>] [--api-key-env <VAR>] [--extra-env <VAR> ...] [--timeout <sec>] [--on-error <block|fallback_native>] [--allow-git-mode] [--scope <global|project>] [--cwd <workspace>] [--json]`
    - `runner-remove <name> [--force] [--scope <global|project>] [--cwd <workspace>] [--json]`
    - `runner-list [--cwd <workspace>] [--json]`
    - `runner-test <name> [--cwd <workspace>] [--json]` (exits `0` on `OK`, `1` on failure)
    - `set-override <platform> <role> [--runner <name|native>] [--model <model>] [--effort <low|medium|high>] [--clear] [--scope <global|project>] [--cwd <workspace>] [--json]`
    - Update `show` text formatter to include a `runner` column (`native` or `<runner-name>`) alongside `role`, `model`, `effort`, `(swarm_model/subagent_alias)`, and `source`.
- **Acceptance:**
  - `python scripts/models.py --help` exits `0` listing `runner-add`, `runner-remove`, `runner-list`, and `runner-test`.
  - `python -c "import tempfile; from pathlib import Path; from core.config import models; td=Path(tempfile.mkdtemp()); models.runner_add('svisor-dsh', api_key_env='SVISOR_API_KEY', scope='global', cwd=td, home=td); models.set_override('claude', 'implementer', runner='svisor-dsh', model='allard-flash', effort='medium', scope='project', cwd=td, home=td); r=models.resolve_role('claude', 'implementer', td, home=td); assert r['runner']=='svisor-dsh' and r['model']=='allard-flash'; print(models._format_show_text(models.resolve_all(td, home=td)))"` exits `0` and prints the `runner` column showing `svisor-dsh`.
  - `python -m pytest -q tests/test_models_config.py -k "not test_schema_version_validation_and_defaults and not test_partial_project_merge and not test_cli_subcommands_parity"` exits `0` (the 3 deferred tests rely on `MODEL_CLIS` sync and v2 test expectation updates in Task 6 & Task 7).

### Task 2 — Implement Execution Wrapper & `dsh` Adapter (`core/config/runner.py`)

- **Agent:** `paddock-implementer`
- **Files:** `core/config/runner.py`
- **Scope:**
  - Create zero-dependency Python 3.12+ stdlib `core/config/runner.py` (`# /// script` / `# requires-python = ">=3.12"`), runnable standalone (`uv run --no-project --script <runner_py> ...`) and importable from both `core.config.runner` and flat `paddock_core/runner.py`, loading sibling `memory.py`/`models.py` or `core.memory.memory`/`core.config.models`.
  - Implement extensible adapter registry (`RunnerAdapter` interface, `AdapterInvocation`, `ADAPTER_REGISTRY = {"dsh": DshAdapter()}`):
    - `DshAdapter`: resolves `binary` via `shutil.which` (handling Windows `.cmd`/`.exe` shims and validated absolute paths), builds `argv` with `shell=False` passing `--profile <profile>` (default `"headless"`), applies model/effort only if verified supported by the booted `dsh` profile or via `dsh` profile config (`cordis.patch.yml`) so unsupported flags never cause CLI errors, and falls back from positional prompt to stdin + cleaned-up temporary UTF-8 prompt file when command length exceeds safe Windows `CreateProcess` argv threshold (e.g., `> 24,000` prompt chars / `> 28,000` total command chars, safely below `32,767`).
  - Implement `execute_task(...)` and `test_runner(...)`:
    1. Resolve `(platform, role)` config from `models.py` (or explicit runner spec). Reject unregistered adapters with `BLOCKED: env`.
    2. Enforce `Mode: git` isolation: if `mode == "git"` and not `allow_git_mode`, do not execute CLI; return `FALLBACK_NATIVE` handoff payload (`handoff: "native"`).
    3. Validate `cwd` exists, is a directory, is not a bare drive root (`C:\`, `D:\`, `/`), and has no symlink/Windows junction escape (`_is_symlink_or_junction`). When `plan_path` is passed, verify containment, existence, and `Agent:`/`Files:` headers.
    4. Detect Windows OneDrive / cloud reparse-point directories (matching `OneDrive*` environment/path segments and Windows `st_file_attributes` / `st_reparse_tag` cloud reparse tags via `os.lstat`) in preflight and emit clear remediation warnings (blocking with `BLOCKED: env` if cloud reparse / `realpath` `EPERM` blocks execution).
    5. Run preflight checks on `binary` (`shutil.which`), `api_key_env`, and `extra_env_passthrough` (present and non-empty in `os.environ`). On failure return `FALLBACK_NATIVE` if `on_error == "fallback_native"`, else fail closed with `BLOCKED: env`.
    6. Snapshot pre-run git state (`git -C <cwd> status --porcelain` + file metadata/digest) and run `subprocess.run(argv, shell=False, cwd=cwd, input=stdin_text, timeout=timeout_seconds, capture_output=True, text=True, encoding="utf-8", errors="replace")`.
    7. Capture post-run `git status --porcelain` and `git diff --stat` to compute `changed_files` (including partial edits left on non-zero exit or timeout).
    8. Redact all values of `api_key_env`, `extra_env_passthrough`, and bearer/token patterns (`[REDACTED]`) before writing full stdout/stderr logs to `<PADDOCK_HOME>/logs/runners/<timestamp>-<role>.log` (checked non-symlink) and before assembling `WORKER_SCHEMA` JSON (`status`: `"DONE"` | `"BLOCKED: env"` | `"FALLBACK_NATIVE"`, `summary`, `evidence` with bounded log tail, `unverified`, `changed_files`).
  - Expose CLI entrypoint (`--platform`, `--role`, `--cwd`, `--prompt` / `--prompt-file`, `--plan-path`, `--mode`, `--runner`, `--model`, `--effort`, `--json`).
- **Acceptance:**
  - `python core/config/runner.py --help` exits `0`.
  - `python -c` smoke invocation in a temp git repo with a mock `dsh` script verifies `status == "DONE"`, accurate `changed_files`, log creation under `<PADDOCK_HOME>/logs/runners/`, secret redaction of `SVISOR_API_KEY`, `BLOCKED: env` on missing env/binary, and `FALLBACK_NATIVE` on `mode="git"`.

### Task 3 — Update Canonical Agent Compiler (`core/config/agents.py`) & `/paddock-models` Skill (`core/skills/paddock-models/SKILL.md`)

- **Agent:** `paddock-implementer`
- **Files:** `core/config/agents.py`, `core/skills/paddock-models/SKILL.md`
- **Scope:**
  - Update `core/config/agents.py`:
    - Leave native (`runner == "native"`, including `models.default_config()`) compilation output 100% unchanged byte-for-byte.
    - When global config binds one or more Claude roles to a non-native `runner` (`runner != "native"`), keep a valid Claude fallback `model:` (`haiku`/`sonnet`/`opus` from the role's tier/default) in YAML frontmatter (so `Mode: git` / `fallback_native` native `Agent` stays valid) and append an external-runner annotation (`<!-- paddock:external-runner ... -->` + clear directive) into the bound `<role>.md` and `builder.md` stating the configured runner, external `model`/`effort`, and instruction to dispatch via `paddock_core/runner.py` instead of native `Agent` (except `Mode: git` when `allow_git_mode: false`).
  - Update `core/skills/paddock-models/SKILL.md`:
    - Keep valid YAML frontmatter (`name: paddock-models`, non-empty `description:`) and zero Claude-only forbidden tokens (`~/.claude`, `superpowers:`, `WebFetch`, `WebSearch`, `NotebookEdit`).
    - Document running `runner-list --cwd <workspace>` alongside `show --cwd <workspace>`, interactive `runner-add`, `runner-remove`, `runner-test`, `set-override --runner <name|native>`, env-var-only `api_key_env` security rule, `on_error` (`block` vs `fallback_native`), `allow_git_mode`, and running `apply --platform claude` after global changes.
- **Acceptance:**
  - `python -c "from pathlib import Path; from core.config import agents, models; rendered = agents.render_all_platforms(Path('.'), models.default_config()); assert len(rendered['antigravity']) == 5 and len(rendered['claude']) == 6; v2 = {'schema_version': 2, 'runners': {'svisor-dsh': {'adapter': 'dsh', 'api_key_env': 'SVISOR_API_KEY'}}, 'overrides': {'claude': {'implementer': {'runner': 'svisor-dsh', 'model': 'allard-flash', 'effort': 'medium'}}}}; cl = agents.render_platform(Path('.'), 'claude', v2); assert 'paddock:external-runner' in cl['implementer.md'] and 'paddock:external-runner' in cl['builder.md'] and '\nmodel: sonnet\n' in cl['implementer.md']; print('OK')"` exits `0` and prints `OK`.
  - `python -c "from pathlib import Path; t = Path('core/skills/paddock-models/SKILL.md').read_text(encoding='utf-8'); assert 'name: paddock-models' in t and 'runner-add' in t and 'runner-test' in t; assert not any(p in t for p in ('~/.claude', 'superpowers:', 'WebFetch', 'WebSearch', 'NotebookEdit')); print('OK')"` exits `0` and prints `OK`.

### Task 4 — Integrate External Runners into Claude Code Hooks & Orchestrating Runbook

- **Agent:** `paddock-implementer`
- **Files:** `platforms/claude/hooks/hooks.json`, `platforms/claude/scripts/claude_hooks.py`, `platforms/claude/skills/orchestrating/SKILL.md`
- **Scope:**
  - Update `platforms/claude/hooks/hooks.json` to add a `PreToolUse` `"Bash"` matcher routing to `claude_hooks.py pre-tool-use` (with `command`, `commandWindows`, and `timeout: 15`).
  - Update `platforms/claude/scripts/claude_hooks.py`:
    - Resolve `"runner"` and runner config alongside `"model"`/`"effort"` in `_resolve_claude_model_state` (failing open to native `balanced` defaults on missing/corrupt `models.json`).
    - Update `handle_session_start` (`_format_session_models_section`) to report non-native runners in `### Paddock Claude Models` (e.g., `implementer=runner:svisor-dsh (allard-flash/medium)`) and emit a dispatch directive noting the `paddock_core/runner.py` invocation path and that external runner outputs must feed into native `verifier`.
    - Update `handle_pre_tool_use`:
      - On `tool_name == "Bash"`: when `not is_subagent` and the command invokes `runner.py`, parse `--role`, `--cwd`, `--plan-path`, and `--mode` safely (`shlex.split`, failing closed on malformed args):
        - Verify `role` is bound to an external runner (`runner != "native"`), else `_deny`.
        - Verify `--mode git` is denied unless `allow_git_mode: true` (directing to native `Agent` `implementer`).
        - Enforce `branch-guard` (`_git_branch` not in `("main", "master")` unless `Mode: diagnose` or `Mode: lookup`) and `plan-gate` (`_validate_plan_gate` when `--plan-path` or `docs/plans/...` is passed, or require `--mode`).
        - Return allow (attaching matched Paddock traps via `_allow_with_context` when present).
        - Leave subagent `Bash` calls and non-`runner.py` `Bash` commands (e.g., `models.py`, read-only `git`, `pytest`) allowed (`{}`).
      - On `tool_name == "Agent"`: after existing `plan-gate` / `Mode: git` checks pass, if `role` is bound to an external runner:
        - Allow cleanly when `Mode: git` and `not allow_git_mode` (so git writes continue routing to native `implementer`).
        - Otherwise if `on_error == "block"`, `_deny` native `Agent` with the exact `runner.py` dispatch hint so Anthropic quota is never spent silently; if `on_error == "fallback_native"`, return non-blocking `_allow_with_context`.
  - Update `platforms/claude/skills/orchestrating/SKILL.md` (keeping single-line quoted `description:` frontmatter) to document dispatching external-runner roles via `runner.py` inside `.worktrees/<slug>`, feeding `WORKER_SCHEMA` output to native `verifier`, and keeping `Mode: git` on native `implementer` unless `allow_git_mode: true`.
- **Acceptance:**
  - `python -m pytest -q tests/test_claude_hooks.py` exits `0` with all existing tests passing.
  - `python -c` smoke invocation of `claude_hooks.handle_pre_tool_use` confirms `Bash` `runner.py` allow inside a feature worktree, deny on `main` / unapproved plan, and `Agent` deny when `on_error == "block"`.

### Task 5 — Integrate External Runners into Antigravity Workflow, Hooks, and Orchestration Docs

- **Agent:** `paddock-implementer`
- **Files:** `platforms/antigravity/workflows/build_plan.py`, `platforms/antigravity/hooks.json`, `platforms/antigravity/scripts/agy_hooks.py`, `platforms/antigravity/rules/AGENTS.md`, `platforms/antigravity/skills/orchestrating/SKILL.md`
- **Scope:**
  - Update `platforms/antigravity/workflows/build_plan.py` (never introducing `__file__`):
    - Preserve `load_models_for_workflow(cwd, args_dict) -> dict[str, str]` behavior for existing callers.
    - Add `load_runners_for_workflow(cwd, args_dict)` and default `runner_fn` executor loading sibling/repo/installed `models.py` and `runner.py` via `_candidate_paddock_files`.
    - Update `run_build_loop(..., runner_fn=...)` so tasks whose resolved role has a non-native `runner` (unless overridden to a bare alias via `Args.models` or running `Mode: git` with `allow_git_mode: false`) execute `runner_fn` inside `cwd` (`Args.worktree`) with `plan_path`, task prompt + matched traps, `model`, and `effort`.
    - Handle `runner_fn` results cleanly: `"FALLBACK_NATIVE"` hands off transparently to native `await agent_fn(...)`; `"BLOCKED: *"` reuses existing `BLOCKED: env` / `plan` / `spec` loop transitions; `"DONE"` / `"DISPUTE"` forwards `evidence` and `changed_files` into native `paddock-verifier` (updating `_verifier_prompt` to display `changed_files` when provided).
  - Update `platforms/antigravity/hooks.json` to add a `PreToolUse` `"run_command"` matcher calling `agy_hooks.py PreToolUse`.
  - Update `platforms/antigravity/scripts/agy_hooks.py`:
    - Update `_resolve_antigravity_models` / `_resolve_antigravity_role` / `_format_session_models_line` to preserve exact native formatting (`role=swarm_model (subagent_alias)`) and report external runner bindings (`role=runner:<name>:<model> (subagent_alias)`) within `MAX_SESSION_MSG_CHARS`.
    - Handle `tool_name == "run_command"` in `handle_pre_tool_use`: return `{"decision": "allow"}` immediately for non-`runner.py` commands; when `CommandLine` invokes `runner.py`, enforce `plan-gate` (Approval Gate 2 on referenced plan or `--mode` check), `branch-guard` (reject non-diagnose/lookup execution on `main`/`master`), and `Mode: git` (`allow_git_mode` check).
  - Update `platforms/antigravity/rules/AGENTS.md` and `platforms/antigravity/skills/orchestrating/SKILL.md` to document optional external CLI runner dispatch in `build_plan.py` and `runner.py` `plan-gate` checks.
- **Acceptance:**
  - `python -m pytest -q tests/test_agy_hooks.py tests/test_agy_workflow.py` exits `0` with all existing tests passing and `build_plan.py` free of `__file__`.

### Task 6 — Update `scripts/sync.py` and `paddock/installer.py`, Run Sync

- **Agent:** `paddock-implementer`
- **Files:** `scripts/sync.py`, `paddock/installer.py`, `platforms/antigravity/scripts/paddock_core/models.py`, `platforms/antigravity/scripts/paddock_core/agents.py`, `platforms/antigravity/scripts/paddock_core/runner.py`, `platforms/antigravity/skills/paddock-models/SKILL.md`, `platforms/claude/scripts/paddock_core/models.py`, `platforms/claude/scripts/paddock_core/agents.py`, `platforms/claude/scripts/paddock_core/runner.py`, `platforms/claude/skills/paddock-models/SKILL.md`
- **Scope:**
  - Update `CORE_CONFIG_FILES` in `scripts/sync.py` to `("models.py", "agents.py", "runner.py")`.
  - Update `_REQUIRED_ANTIGRAVITY_ASSETS` and `_REQUIRED_BUNDLE_ASSETS` in `paddock/installer.py` to include `platforms/antigravity/scripts/paddock_core/runner.py` and `platforms/claude/scripts/paddock_core/runner.py`.
  - Run `python scripts/sync.py` to sync updated `core/config/{models,agents,runner}.py` and `core/skills/paddock-models/SKILL.md` into `platforms/antigravity/` and `platforms/claude/`.
- **Acceptance:**
  - `python scripts/sync.py --check` exits `0` printing `OK: zero sync drift`.

### Task 7 — Add Unit Tests for `models.py` v2, `runner.py`, and Agent Runner Annotations

- **Agent:** `paddock-implementer`
- **Files:** `tests/test_models_config.py`, `tests/test_runner.py`, `tests/test_agents_standard.py`
- **Scope:**
  - Update and extend `tests/test_models_config.py`:
    - Update schema validation assertions for `schema_version` `1` and `2` (rejecting `"runners"`/override `"runner"` in v1 and rejecting `0`/`3`/`99`) and update the 5 existing `resolve_role`/`show --json` exact-dict assertions to include `"runner": "native"`.
    - Test `runners.<name>` validation (`adapter: "dsh"`), `overrides.<platform>.<role>.runner` bindings (including project binding to global runner, project `{"runner": "native"}` opt-out, and external model IDs with `/`), rejection of unsupported v1 adapters/reserved fields (`provider`, `argv_template`), raw API key strings in `api_key_env`/`extra_env_passthrough`, unsafe chars in `binary`/`model`/`profile`, `timeout_seconds` clamping `[30, 3600]`, dangling `runner-remove` refusal vs `--force`, and CLI parity for `runner-add`, `runner-remove`, `runner-list`, `runner-test`, `set-override --runner`, and `show` `runner` column across `scripts/models.py` and synced `paddock_core/models.py`.
  - Create `tests/test_runner.py`:
    - Test `dsh` adapter argv building (`shell=False`, `--profile headless`), `shutil.which` Windows `.cmd`/`.exe` shim resolution, >32KB prompt fallback to stdin + temp UTF-8 prompt file (verifying cleanup).
    - Test preflight fail-closed `BLOCKED: env` on missing binary, missing/empty `api_key_env` or `extra_env_passthrough`, bare drive roots (`C:\`, `/`), symlink/junction escape, and OneDrive/cloud reparse-point detection/warning.
    - Test `on_error: "fallback_native"` returning `FALLBACK_NATIVE`, and `Mode: git` returning `FALLBACK_NATIVE` when `allow_git_mode: false` while executing when `allow_git_mode: true`.
    - Test timeout handling, secret redaction (`api_key_env` and `extra_env_passthrough` values scrubbed to `[REDACTED]` in log files, `evidence`, and JSON output), log file creation under `<PADDOCK_HOME>/logs/runners/`, and accurate `WORKER_SCHEMA` JSON + `changed_files` capture (including partial edits on timeout/failure).
  - Extend `tests/test_agents_standard.py`:
    - Verify `render_platform(..., "claude", v2_cfg)` annotates runner-bound role profiles and `builder.md` while keeping valid Claude frontmatter `model:` and preserving byte-for-byte identical output when `runner == "native"`.
- **Acceptance:**
  - `python -m pytest -q tests/test_models_config.py tests/test_runner.py tests/test_agents_standard.py` exits `0` with all tests passing and zero skipped assertions.

### Task 8 — Extend Sync Drift, CLI/Bundle, Hook, and Workflow Integration Tests & Verify Wheel Bundle

- **Agent:** `paddock-implementer`
- **Files:** `tests/test_sync_drift.py`, `tests/test_paddock_cli.py`, `tests/test_agy_hooks.py`, `tests/test_agy_workflow.py`, `tests/test_claude_hooks.py`
- **Scope:**
  - Extend `tests/test_sync_drift.py` to assert `runner.py` presence under `platforms/{antigravity,claude}/scripts/paddock_core/` and test `runner.py` drift detection and repair.
  - Extend `tests/test_paddock_cli.py` to verify `verify_bundle_integrity` catches missing `platforms/{antigravity,claude}/scripts/paddock_core/runner.py` and test `paddock models runner-list` / `runner-add` delegation.
  - Extend `tests/test_agy_hooks.py` to test `SessionStart` external runner reporting, `PreToolUse` `run_command` `plan-gate` / `branch-guard` / `Mode: git` enforcement on `runner.py` (plus passthrough on normal commands), and `hooks.json` `run_command` matcher.
  - Extend `tests/test_agy_workflow.py` to run `build_plan.py` with a mock `dsh` executable verifying `Args.worktree` confinement, Gate 2 compatibility, `WORKER_SCHEMA` + `changed_files` handoff to `paddock-verifier`, `FALLBACK_NATIVE` handoff to `agent_fn`, `BLOCKED: env` retry/escalation, and `Mode: git` native routing when `allow_git_mode: false`.
  - Extend `tests/test_claude_hooks.py` to test `hooks.json` `Bash` matcher, `SessionStart` external runner summary + dispatch directive, `PreToolUse` `Bash` `runner.py` allow inside feature worktree (with trap `additionalContext`) vs denials on `main` / unapproved plan / native role / `Mode: git`, and `PreToolUse` `Agent` denial under `on_error: "block"` vs allowance on `Mode: git` / `fallback_native`.
  - Build a wheel into a temporary directory outside the repo (`uv build --wheel --out-dir <temp_dist>`) and inspect `paddock/_bundle/` contents for `core/config/runner.py` and `platforms/{antigravity,claude}/scripts/paddock_core/runner.py` with zero `__pycache__`, `*.pyc`, `*.pyo`, or `.pytest_cache` entries (leaving zero stray `dist/` files in the worktree).
- **Acceptance:**
  - `python scripts/sync.py --check` exits `0` printing `OK: zero sync drift`.
  - `python -m pytest -q` runs the full repository test suite and exits `0` with zero failures and zero skipped assertions.
  - Wheel bundle inspection exits `0` with `runner.py` present in `core/config/` and both `platforms/*/scripts/paddock_core/` paths, and `git status --short` shows no stray `dist/` directory.

### Task 9 — Update `README.md` and `CHANGELOG.md`

- **Agent:** `paddock-generalist`
- **Files:** `README.md`, `CHANGELOG.md`
- **Scope:**
  - Update `README.md`:
    - Add `core/config/runner.py` to `Repository Layout`.
    - Document `schema_version: 2` External CLI Runners (`runner-add`, `runner-list`, `runner-test`, `runner-remove`, `set-override --runner`, `on_error`, `allow_git_mode`, env-var-only `api_key_env`, `~/.paddock/logs/runners/`, and Antigravity / Claude Code integration).
  - Update `CHANGELOG.md` under `## [Unreleased]` with concise `Added`, `Changed`, and `Security` bullets covering `schema_version: 2` runners, `core/config/runner.py` (`dsh` adapter), CLI/`/paddock-models`, Antigravity & Claude Code integration, sync/bundle updates, and test coverage.
- **Acceptance:**
  - `python scripts/sync.py --check` exits `0` printing `OK: zero sync drift`.
  - `python -m pytest -q` exits `0` with all tests passing.
