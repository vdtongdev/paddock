---
name: orchestrating
description: "Claude Code Paddock orchestrator runbook for two-lane routing, User Approval Gates 1 & 2, paddock-worktree MCP setup, builder and external CLI runner dispatch, and Mode: git writes."
---

# Paddock Orchestrating (Claude Code)

Follow `core/specs/loop-contract.md` using Claude Code's native primitives:

1. **Pure Orchestrator:** Main session clarifies, writes specs, reviews plans, handles escalations, and delivers final summaries (`guard` and `search-guard` enforce no direct edits or searches from main session).
2. **Bug Intake:** Always dispatch `implementer` with `Mode: diagnose` first (failing regression test + root cause `file:line`).
3. **Quick Lane:** Single worker dispatch with `Mode: quick` (`<= 3` known files, no open decisions, no auth/secrets/migrations/public API, one check command). Two `FAIL: impl` or `BLOCKED` promotes to Plan lane.
4. **Plan Lane:**
   - Call `mem_select` via `paddock-mem` MCP for relevant traps and conventions.
   - Author `docs/specs/<slug>.md` (Security + optional UI Design) and **STOP for User Approval Gate 1**.
   - Dispatch `planner` referencing the approved spec to author `docs/plans/<slug>.md`.
   - Review plan vs. spec and **STOP for User Approval Gate 2**.
   - Call `paddock-worktree` (`mcp__plugin_paddock_paddock-worktree__worktree_create`) directly (or delegate to fast-tier, shell-free `generalist` with `mcp` capability) to create/reuse `.worktrees/<slug>`, then pass the returned `worktree_path` to `builder` referencing the approved plan path (or execute tasks directly via `runner.py` + native `verifier` when worker roles use external runners).
   - Present one concise summary quoting observed verifier evidence.
5. **External CLI Runners (`paddock_core/runner.py`):**
   - `SessionStart` reports any non-native role bindings in `### Paddock Claude Models` (e.g., `implementer=runner:svisor-dsh (allard-flash/medium)`). Configure or inspect bindings via `/paddock-models` or `paddock_core/models.py`.
   - Dispatch external-runner roles via `Bash` inside `.worktrees/<slug>` instead of native `Agent`:
     `uv run --no-project --script "${CLAUDE_PLUGIN_ROOT}/scripts/paddock_core/runner.py" --platform claude --role <role> --cwd <worktree_path> [--plan-path docs/plans/<slug>.md | --mode <quick|diagnose|lookup>] --prompt <task> --json`
   - `PreToolUse` on `Bash` enforces that `--role` is bound to an external runner (`runner != "native"`), blocks `main`/`master` unless `--mode diagnose` or `--mode lookup`, validates Approval Gate 2 when `--plan-path` or `docs/plans/...` is passed (otherwise requires `--mode`), and attaches matched Paddock traps into context.
   - Native `Agent` calls for an external-runner role are denied when `on_error == "block"` (to prevent silent Anthropic quota spend) and emit fallback guidance when `on_error == "fallback_native"`.
   - Feed `runner.py` `WORKER_SCHEMA` JSON output (`status`, `summary`, `evidence`, `unverified`, `changed_files`, `log_path`) directly into native `Agent` `verifier` for independent verification; on `BLOCKED: env`, inspect `log_path` and partial `changed_files` before retrying or escalating; on `FALLBACK_NATIVE`, fall back to native `Agent`.
6. **Worktree MCP & Git Writes (`Mode: git`):**
   - **Worktree lifecycle (`paddock-worktree` MCP):** `worktree_create` updates `.git/info/exclude` (never tracked `.gitignore`), copies matching untracked specs/plans preserving `mtime` (Gate 2 enforced if `plan_path` is passed), and runs non-fatal `codegraph init -y` if `.codegraph/` exists; `worktree_list` inspects registered checkouts; `worktree_remove` triggers a `PreToolUse` `ask` confirmation prompt and deletes strictly non-force (`git worktree remove` + optional `git branch -d` only, never `--force` or `-D`).
   - **CLI parity/fallback:** `paddock worktree <create|list|remove>` (`--json`).
   - **Commits & PRs:** Always keep `Mode: git` on native `Agent` `implementer` with intent only (never external runners unless `allow_git_mode: true` is explicitly configured; never `--tags`/`--follow-tags` or force-deletes without explicit user approval).
