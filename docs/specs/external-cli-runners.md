# Specification: Optional External CLI Role Runners for Paddock

Date: 2026-11-30
Status: Approved (Gate 1)

> [!NOTE]
> This feature is **100% opt-in**. Existing `schema_version: 1` `~/.paddock/models.json` and per-project configurations continue to run on native host subagents with zero changes.

## 1. Overview & Motivation

Users frequently work with two separate AI backends at the same time:
- A primary consumer or enterprise subscription (such as **Claude Pro/Max** or **Google AI Pro / Antigravity**) for high-reasoning orchestration, planning, and code review.
- A separate or custom API (such as a company OpenAI-compatible gateway serving `allard-flash`, a local model server, or a dedicated coding endpoint) for execution tasks.

Routing consumer subscription OAuth tokens through third-party proxies violates provider Terms of Service and risks account bans, while manual `CLAUDE.md` instructions are fragile and platform-specific.

This specification adds **External CLI Role Runners** to Paddock so users can optionally bind any Paddock role (`generalist`, `implementer`, `ui`, `planner`, `builder`, `verifier`) on a target platform to an external headless CLI harness — starting with **`dsh`** (`@deepseek-ai/dsh`) in v1 — with its own `model` and `effort`, while keeping the Orchestrator and other roles on the native host subscription.

---

## 2. Goals & Non-Goals

### Goals
- **Opt-in per-role delegation:** Allow users to select `(role, runner, model, effort)` per platform (`global` or `project` scope) via `/paddock-models` and `paddock_core/models.py`.
- **`dsh`-first in v1, extensible schema:** Implement the `dsh` adapter in v1 while keeping the `adapter` field in the schema so additional adapters can plug in later without breaking configs.
- **Claude Code & Antigravity in v1:** Support both **Claude Code** and **Antigravity** via a shared `paddock_core/runner.py` module, structured so `codex`, `copilot`, and `pi` can opt in later.
- **Contract parity:** Return standard `WORKER_SCHEMA` JSON (`status`, `summary`, `evidence`, `unverified`, `changed_files`) and preserve Paddock's Gate 1 / Gate 2, worktree isolation, and native `verifier` review.
- **Fail-closed by default:** Missing binaries, missing API key env vars, auth failures, or timeouts emit `BLOCKED: env` by default so personal subscription quota is never spent silently; allow explicit per-runner `on_error: "fallback_native"` opt-in.
- **`Mode: git` safety:** Keep `Mode: git` (commits, pushes, PRs) on the native host `implementer` by default unless `allow_git_mode: true` is explicitly enabled.

### Non-Goals (Future Extensions)
- **Additional CLI adapters (`pi`, `opencode`, `codex`, `custom` argv templates):** Deferred to future versions; v1 supports `adapter: "dsh"` only.
- **No built-in HTTP agent loop:** Paddock will not implement its own OpenAI-compatible tool-calling loop; external execution is delegated to dedicated CLI harnesses.
- **No consumer OAuth bridging:** Paddock will never extract or proxy Claude Pro/Max or Google AI Pro OAuth tokens into third-party tools.
- **No plaintext secrets in config:** Raw API keys must never be stored in `~/.paddock/models.json` or project `models.json` files.

---

## 3. Configuration Schema (`~/.paddock/models.json`, `schema_version: 2`)

### Backward Compatibility
- `paddock_core/models.py` accepts both `schema_version: 1` and `schema_version: 2`.
- `ALLOWED_CONFIG_KEYS` adds optional top-level `"runners"`.
- A `schema_version: 1` config without `"runners"` behaves identically to today. Adding a runner or binding a role to a runner writes `schema_version: 2`.

### Runner Definition (`runners.<runner-name>`)
Each key under `"runners"` must match `^[a-z0-9][a-z0-9._-]{1,63}$`.

| Field | Type | Required | Default | Description |
| :--- | :--- | :--- | :--- | :--- |
| `adapter` | `string` | Yes | — | `"dsh"` in v1 (extensible for future adapters). |
| `binary` | `string` | No | `"dsh"` | Executable name or absolute path (no shell metacharacters). |
| `profile` | `string` | No | `"headless"` | `dsh` profile name (e.g., `"headless"`). |
| `api_key_env` | `string` | No | — | Env var name checked before launch (`^[A-Z_][A-Z0-9_]{0,63}$`). |
| `extra_env_passthrough` | `list[string]` | No | `[]` | Additional env var names validated against the same env regex. |
| `timeout_seconds` | `integer` | No | `600` | Execution timeout in seconds (clamped to `[30, 3600]`). |
| `on_error` | `string` | No | `"block"` | `"block"` (emit `BLOCKED: env`) or `"fallback_native"` (hand back to native subagent). |
| `allow_git_mode` | `boolean` | No | `false` | If `false`, `Mode: git` always routes to native host `implementer`. |

*(Future adapter fields such as `provider` or `argv_template` are reserved for post-v1 adapters and rejected in v1 validation.)*

### Role Binding (`overrides.<platform>.<role>`)
Existing role override entries gain an optional `"runner"` field:
- Omitted or `"native"`: runs on the host platform's native subagent (default).
- `"<runner-name>"`: must reference a runner defined in the merged effective `"runners"` map (project `runners` override global `runners` by name).

### Concrete Example
Example `~/.paddock/models.json` for **Claude Code** keeping **Opus** as Orchestrator, **Sonnet** as Planner and Verifier, and delegating **Implementer** to `dsh --profile headless` (`allard-flash`):

```json
{
  "schema_version": 2,
  "preset": "balanced",
  "runners": {
    "svisor-dsh": {
      "adapter": "dsh",
      "profile": "headless",
      "api_key_env": "SVISOR_API_KEY",
      "timeout_seconds": 600,
      "on_error": "block",
      "allow_git_mode": false
    }
  },
  "roles": {
    "generalist": "fast",
    "implementer": "workhorse",
    "ui": "workhorse",
    "planner": "workhorse",
    "builder": "workhorse",
    "verifier": "workhorse"
  },
  "overrides": {
    "claude": {
      "implementer": {
        "runner": "svisor-dsh",
        "model": "allard-flash",
        "effort": "medium"
      }
    },
    "antigravity": {}
  }
}
```

---

## 4. `dsh` Adapter Preset (`paddock_core/runner.py`)

`runner.py` implements an internal adapter interface so future adapters (`pi`, `opencode`, `codex`, `custom`) can be registered without changing the orchestrator or schema structure. In v1, only the `dsh` adapter is registered:

| Adapter | Default Binary | `profile` Mapping | `model` & `effort` Mapping | Prompt Passing |
| :--- | :--- | :--- | :--- | :--- |
| `dsh` | `dsh` | `--profile <profile>` (defaults to `headless` if omitted) | Applied via `dsh` profile config (`cordis.patch.yml`) or model/effort flags when supported | Positional argument, falling back to stdin / temp UTF-8 prompt file when prompt exceeds safe Windows argv length (`32,767` chars) |

All executions build an argv list and run with `shell=False`.

---

## 5. CLI & `/paddock-models` UX

### New `paddock_core/models.py` Subcommands
```bash
# Register or update a runner (defaults to --adapter dsh)
uv run --no-project --script <models_py> runner-add <name> \
  [--adapter dsh] [--binary <path>] [--profile <name>] \
  [--api-key-env <VAR>] [--timeout <sec>] \
  [--on-error <block|fallback_native>] [--allow-git-mode] \
  --scope <global|project> --cwd <workspace>

# Remove a runner (fails if still referenced by an override unless --force)
uv run --no-project --script <models_py> runner-remove <name> --scope <global|project> --cwd <workspace>

# List configured runners
uv run --no-project --script <models_py> runner-list --cwd <workspace> [--json]

# Preflight binary, env var, and run a "Reply with OK only" smoke test
uv run --no-project --script <models_py> runner-test <name> --cwd <workspace>

# Bind a role to a runner, model, and effort
uv run --no-project --script <models_py> set-override <platform> <role> \
  --runner <name|native> --model <model> [--effort <low|medium|high>] \
  --scope <global|project> --cwd <workspace>
```

### Updated `show` Output
`models.py show --cwd <workspace>` adds a `runner` column (`native` or `<runner-name>`) alongside `role`, `model`, `effort`, and `source`.

### Updated `/paddock-models` Interactive Skill
1. Run `show --cwd <workspace>` and `runner-list --cwd <workspace>`.
2. Prompt for **Scope** (`global` vs `project`) and **Action** (including `runner-add`, `runner-test`, and `set-override` with runner selection).
3. When binding a role, let the user choose:
   - **Role** (`generalist`, `implementer`, `ui`, `planner`, `builder`, `verifier`)
   - **Runner** (`native` or any defined runner)
   - **Model** (concrete model ID, e.g., `allard-flash`)
   - **Effort** (`low`, `medium`, `high`)
4. Re-run `show` (and `apply --platform claude` if `global` changed) and display the updated effective table.

---

## 6. Execution Wrapper (`paddock_core/runner.py`) & Platform Integration

```mermaid
flowchart LR
    Orch["Orchestrator (Opus / Gemini)"] --> Wrap["paddock_core/runner.py"]
    Wrap -->|"Gate 2 + Worktree + Preflight"| Check{"Mode: git or Preflight Fail?"}
    Check -->|"Mode: git & !allow_git_mode"| Native["Native Host Implementer"]
    Check -->|"Preflight Fail (block)"| Blocked["WORKER_SCHEMA: BLOCKED: env"]
    Check -->|"Preflight Fail (fallback_native)"| Native
    Check -->|"OK"| CLI["External CLI (dsh)"]
    CLI -->|"Exit + git diff capture"| Out["WORKER_SCHEMA JSON"]
    Out --> Ver["Native Verifier (Sonnet / Gemini)"]
```

### `runner.py` Execution Lifecycle
1. **Resolve configuration:** Load effective `models.json` (`global` + `project`) for `(platform, role)` and look up the bound runner.
2. **Check `Mode: git`:** If `--mode git` and `allow_git_mode` is `false`, return a structured handoff directive telling the orchestrator to use the native host `implementer`.
3. **Validate Gate 2 & `cwd`:** Verify the target worktree/cwd exists, is not a bare drive root, is not a symlink/junction escape, and (when a plan path is passed) satisfies Gate 2.
4. **Preflight checks:**
   - Resolve `binary` via `shutil.which` (handling Windows `.cmd` / `.exe` shims).
   - Verify `api_key_env` and `extra_env_passthrough` are present and non-empty in `os.environ`.
   - On failure: emit `BLOCKED: env` (or `FALLBACK_NATIVE` if `on_error == "fallback_native"`).
5. **Snapshot pre-run git state:** Capture `git status --porcelain` in `cwd`.
6. **Execute `dsh`:** Run `subprocess.run(argv, shell=False, cwd=cwd, timeout=timeout_seconds, capture_output=True, text=True)`.
7. **Capture post-run state & emit `WORKER_SCHEMA`:**
   - Compute `changed_files` from post-run `git status --porcelain` and `git diff --stat`.
   - Write full stdout/stderr to a scratch log file under `~/.paddock/logs/runners/<timestamp>-<role>.log` and include a bounded tail in `evidence`.
   - Emit JSON matching `WORKER_SCHEMA`:
     - Exit `0`: `status: "DONE"`, `summary`, `evidence` (command, exit code, log path, `git diff --stat`), `unverified: ["Awaiting native verifier"]`, `changed_files`.
     - Non-zero exit or timeout: `status: "BLOCKED: env"`, error summary, log path, and any partial `changed_files` left in the worktree.

### Platform Integration (v1)

#### Claude Code
- **Hook enforcement:** `PreToolUse` guard whitelists `runner.py` execution inside the approved worktree for roles configured with an external runner, while keeping direct edits blocked in the main orchestrator session.
- **Static profile rendering:** `models.py apply --platform claude` annotates static agent profiles or session context so the orchestrator dispatches configured roles via `runner.py` instead of the native `Agent` tool.
- **Verification:** Output feeds directly into the native **Sonnet** `verifier` (reviewing `git diff` and running test commands).

#### Antigravity
- **`workflows/build_plan.py`:** When `models.py` resolves a non-native `runner` for a plan task's role, `build_plan.py` executes `paddock_core/runner.py` inside `Args.worktree` and passes the resulting `WORKER_SCHEMA` payload to `paddock-verifier`.
- **`agy_hooks.py`:** `SessionStart` reports any non-native role runners in the effective model summary; `plan-gate` enforces Gate 2 before `runner.py` runs.

---

## 7. Security

1. **Env-var-only secrets:** `api_key_env` must match `^[A-Z_][A-Z0-9_]{0,63}$`. Reject values that look like raw tokens (e.g., `sk-...`, `Bearer ...`, or containing `-`/whitespace). Redact any resolved `api_key_env` / `extra_env_passthrough` values from `runner.py` logs and `WORKER_SCHEMA` output.
2. **Argv-only execution (`shell=False`):** Never invoke a shell string. Validate `model`, `effort`, `profile`, and `binary` against `UNSAFE_MODEL_CHARS` (`\n\r\t\0'"\$`!;|&<>(){}[]#:,?*~ `).
3. **Path & worktree confinement:** Reuse `_is_symlink_or_junction()` from `models.py`; reject bare drive roots (e.g., `C:\`, `D:\`) and warn/block on Windows OneDrive/cloud reparse-point directories that cause `realpath` `EPERM` errors in `dsh`.
4. **`Mode: git` isolation:** External CLI runners cannot commit, push, or open PRs unless `allow_git_mode: true` is explicitly set by the user.
5. **Atomic config writes:** Reuse `models.py`'s atomic temp-file + replace pattern for `schema_version: 2` writes.

---

## 8. Windows & Operational Edge Cases

- **32KB `CreateProcess` limit:** Pass large task prompts via stdin or a temporary UTF-8 prompt file instead of inline CLI flags.
- **npm `.cmd` shims on Windows:** Resolve `dsh` with `shutil.which("dsh")` so global npm shims (`dsh.cmd`) execute cleanly with `shell=False` via `subprocess.run`.
- **OneDrive Known Folder Move:** Detect OneDrive-redirected `cwd` paths in preflight and warn with a clear remediation message rather than letting `dsh` crash with `EPERM`.
- **Partial edits on timeout/failure:** Always capture `changed_files` in `BLOCKED: env` so the orchestrator or user knows whether the worktree has uncommitted changes before retrying or resetting.

---

## 9. Verification & Acceptance Criteria

1. **`models.py` unit tests:**
   - Backward-compatible loading of `schema_version: 1` configs.
   - Validation of `schema_version: 2` `runners` (`adapter: "dsh"`) and `overrides.<platform>.<role>.runner` references.
   - Rejection of unsupported adapters in v1, raw API keys in `api_key_env`, unsafe characters in `binary`/`model`/`profile`, and dangling `runner-remove` references.
   - `runner-add`, `runner-remove`, `runner-list`, `set-override --runner`, and `show` output formatting.
2. **`runner.py` unit tests:**
   - Argv construction for `dsh` with `shell=False`.
   - Missing binary and missing `api_key_env` fail closed with `BLOCKED: env` (and return `FALLBACK_NATIVE` when `on_error: "fallback_native"`).
   - Timeout enforcement and secret redaction in logs/errors.
   - `Mode: git` blocked from external runner when `allow_git_mode` is `false`.
   - Accurate `WORKER_SCHEMA` JSON and `changed_files` reporting.
3. **Workflow integration test:**
   - Run `workflows/build_plan.py` with a mock `dsh` script verifying `worktree` confinement, Gate 2 check, `WORKER_SCHEMA` output, and handoff to `paddock-verifier`.
4. **End-to-end Windows smoke test:**
   - Configure `svisor-dsh` (`dsh --profile headless`, `api_key_env: "SVISOR_API_KEY"`) for `claude.implementer` (`allard-flash`, `medium`).
   - Run `runner-test svisor-dsh` -> returns `OK`.
   - Execute a Plan-lane task in **Claude Code** (`Opus` Orchestrator -> `Sonnet` Planner -> `dsh` Implementer -> `Sonnet` Verifier) and verify zero Anthropic quota is spent on implementation.
