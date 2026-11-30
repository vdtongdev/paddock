---
name: paddock-models
description: Interactive multi-platform Paddock agent model and external CLI runner configuration workflow via /paddock-models and models.py.
---

# Paddock Model & Runner Configuration (`/paddock-models`)

Configure Paddock's versioned multi-platform model settings and optional external CLI runners (`~/.paddock/models.json` and per-project `~/.paddock/projects/<repo-slug>/models.json`) across `antigravity`, `claude`, `codex`, `copilot`, and `pi` without modifying target repositories.

## Locating the CLI

Resolve `models.py` in this order:
1. Installed plugin copy: `<plugin_root>/scripts/paddock_core/models.py` (for example `~/.gemini/config/plugins/paddock/scripts/paddock_core/models.py` on Antigravity, or the active Paddock plugin install path).
2. Paddock repository fallback: `scripts/models.py` (when working inside the Paddock repository).

Invoke commands with `uv run --no-project --script <models_py> ...` (or `python <models_py> ...` when `uv` is unavailable).

## Interactive Workflow

### 1. Inspect Current Effective Models and Runners

Run both `show` and `runner-list` for the current workspace first:

```bash
uv run --no-project --script <models_py> show --cwd <workspace>
uv run --no-project --script <models_py> runner-list --cwd <workspace>
```

- Pass `--platform <antigravity|claude|codex|copilot|pi>` to `show` to narrow output, or `--json` on either command for structured output.
- Present the observed schema version (`1` or `2`), active preset, global/project config status, effective table (`runner`, `model`, `effort`, and `source` layer: `project-override`, `project-tier`, `global-override`, `global-tier`, or `default`), and any configured external runners from `runner-list`.
- On `antigravity`, `show` prints both `swarm_model` (`<model>-<effort>` for `swarm`) and `subagent_alias` (`flash`, `pro`, `inherit`, or `flash_lite` for `invoke_subagent` / `run_workflow`).

### 2. Prompt for Scope and Action

Ask the user interactively (using `ask_question` if available, otherwise a direct prompt) for:

1. **Scope:**
   - `global`: `~/.paddock/models.json` (shared default across repositories).
   - `project`: `~/.paddock/projects/<repo-slug>/models.json` (shared across main checkout and `.worktrees/*` for the current repository).
   - `all`: supported only by `reset` to clear both global and project configs.
2. **Action and arguments:**
   - `preset` — apply a built-in role tier/effort preset (`budget`, `balanced`, `quality`).
   - `set-provider` — switch one platform's tier catalog to a built-in provider:
     - `antigravity`: `google` (default), `anthropic`, `native`
     - `claude`: `anthropic` (default)
     - `codex`: `openai` (default)
     - `copilot`: `anthropic` (default), `openai`, `google`
     - `pi`: `anthropic` (default), `openai`, `google`
   - `set-role` — assign a role (`generalist`, `implementer`, `ui`, `planner`, `builder`, `verifier`) to an abstract tier (`fast`, `workhorse`, `flagship`) and optional `--effort <low|medium|high>` across all platforms.
   - `set-tier` — customize a concrete `--model <model>` and optional `--effort <low|medium|high>` for one `(platform, tier)` pair.
   - `runner-add` — register or update an external CLI runner (`schema_version: 2`, `dsh` adapter in v1):
     - Ask for runner `<name>` (`^[a-z0-9][a-z0-9._-]{1,63}$`, never `native`), optional `--binary` (default `dsh`), `--profile` (default `headless`), `--api-key-env <VAR>` / `--extra-env <VAR> ...`, `--timeout <30..3600>` (default `600`), `--on-error <block|fallback_native>`, and `--allow-git-mode`.
   - `runner-remove` — remove a configured external CLI runner (`--force` required if still referenced by overrides).
   - `runner-test` — run preflight checks (workspace, binary resolution, env vars) and a `"Reply with OK only."` smoke invocation against a configured runner.
   - `set-override` — pin (`[--runner <name|native>] [--model <model>] [--effort <low|medium|high>]`) or clear (`--clear`) a per-platform per-role override:
     - When binding a role interactively, prompt for **Platform**, **Role**, **Runner** (`native` or a defined runner from `runner-list`), **Model** (e.g., `allard-flash`), and **Effort** (`low`, `medium`, `high`).
     - Use `--runner native` (for example in `project` scope) to opt a role back into native tier resolution without inheriting a global external runner.
   - `reset` — delete custom config for `global`, `project`, or `all` and restore `balanced` defaults.

Validation and security notes:
- **Env-var-only secrets (`api_key_env` / `extra_env_passthrough`):** Always pass environment variable names matching `^[A-Z_][A-Z0-9_]{0,63}$` (for example `SVISOR_API_KEY`). Never store or pass raw API keys, bearer tokens, or `KEY=VALUE` assignments into `models.json`; `models.py` rejects secret-like strings.
- **`on_error` policy:** `block` (default, fail-closed) returns `BLOCKED: env` on preflight or CLI errors so personal subscription quota is never spent silently; `fallback_native` hands execution back to the native platform subagent on failure.
- **`allow_git_mode` safety:** Disabled (`false`) by default so `Mode: git` (commits, pushes, PRs) always routes to native `implementer` unless `--allow-git-mode` is explicitly enabled.
- **Model IDs & aliases:** Bare Antigravity aliases (`inherit`, `flash_lite`, `flash`, `pro`) do not accept `--effort`. Native `antigravity` and `claude` accept single-segment model IDs (`^[a-z0-9][a-z0-9._-]{1,63}$`); `codex`, `copilot`, and `pi` accept bare IDs or `<provider>/<model-id>`; external runner overrides (`--runner <name>`) accept `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?$`.

### 3. Execute the CLI Subcommand (and `apply` for Global Static Profiles)

Run the selected subcommand against `<workspace>`:

```bash
uv run --no-project --script <models_py> preset <budget|balanced|quality> --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> set-provider <platform> <provider> --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> set-role <role> <fast|workhorse|flagship> [--effort <low|medium|high>] --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> set-tier <platform> <fast|workhorse|flagship> --model <model> [--effort <low|medium|high>] --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> runner-add <name> [--adapter dsh] [--binary <path>] [--profile <name>] [--api-key-env <VAR>] [--extra-env <VAR> ...] [--timeout <sec>] [--on-error <block|fallback_native>] [--allow-git-mode] --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> runner-remove <name> [--force] --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> runner-test <name> --cwd <workspace>
uv run --no-project --script <models_py> set-override <platform> <role> [--runner <name|native>] [--model <model>] [--effort <low|medium|high>] --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> set-override <platform> <role> --clear --scope <global|project> --cwd <workspace>
uv run --no-project --script <models_py> reset --scope <global|project|all> --cwd <workspace>
```

When updating `global` settings (including external runner bindings via `runner-add`, `runner-remove`, `set-override`, or `reset` with `--scope global` or `--scope all`), run `apply --platform claude` so installed static Claude agent profiles (`<role>.md` and `builder.md`) update their fallback frontmatter and external-runner dispatch annotations:

```bash
uv run --no-project --script <models_py> apply --platform claude --cwd <workspace>
```

- Use `--platform all` to update all installed static plugin agent targets, or `--dry-run` to preview changes first.
- `apply` renders installed static profiles from global `~/.paddock/models.json` only (project overrides are surfaced dynamically by hooks and workflows) and never modifies tracked files in the Paddock repository.

### 4. Refresh and Report Observed Output

Re-run `show` and `runner-list` after the update (and after `apply`, when run):

```bash
uv run --no-project --script <models_py> show --cwd <workspace>
uv run --no-project --script <models_py> runner-list --cwd <workspace>
```

Report to the user:
- The exact CLI command(s) executed (including `runner-test` results if run).
- The `apply` target summary if `apply` was run.
- The refreshed `show` and `runner-list` output with exact observed runners, models, efforts, aliases, and source layers.
