"""Unit tests for Antigravity deterministic workflow platforms/antigravity/workflows/build_plan.py."""

from __future__ import annotations

import ast
import datetime
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from core.config import models
from core.memory import memory
from platforms.antigravity.scripts import agy_hooks

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / "platforms" / "antigravity" / "workflows" / "build_plan.py"


def _drive_coro(coro):
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Coroutine yielded unexpectedly without event loop I/O")


def _load_workflow_namespace(extra_globals: dict | None = None) -> dict:
    src = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "__file__" not in src, "build_plan.py must not depend on __file__"
    code = compile(src, "<workflow>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict = {}
    if extra_globals:
        ns.update(extra_globals)
    coro = eval(code, ns, ns)
    if inspect.iscoroutine(coro):
        _drive_coro(coro)
    return ns


def _write_sample_plan(path: Path) -> None:
    path.write_text(
        """# Sample Plan

### Task 1 — Implement Core
- **Agent:** paddock-implementer
- **Files:** core/app.py, tests/test_app.py
- **Scope:** Add feature X.
- **Acceptance:** `python -m pytest -q tests/test_app.py` passes.

### Task 2 — Update Docs
- **Agent:** generalist
- **Files:** README.md
- **Scope:** Document feature X.
- **Acceptance:** README mentions X.
""",
        encoding="utf-8",
    )


def test_parse_plan_and_happy_path_with_trap_injection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PADDOCK_HOME", str(tmp_path / "paddock"))
    repo = tmp_path / "repo"
    (repo / "core" / "memory").mkdir(parents=True)
    # Copy memory.py into temp repo so load_traps_for_task resolves cleanly
    (repo / "core" / "memory" / "memory.py").write_text(
        (REPO_ROOT / "core" / "memory" / "memory.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    memory.write_entry(
        repo,
        "project",
        "core-trap",
        "Watch core/app.py",
        {
            "type": "project",
            "trap": True,
            "paths": ["core/**"],
            "status": "active",
            "verified": "human",
            "verified_on": "2026-11-23",
            "stale_after": "2027-05-23",
        },
        "**Symptom:** Bug.\n**Cause:** C.\n**Do instead:** Fix.\n",
    )

    plan_file = repo / "plan.md"
    _write_sample_plan(plan_file)

    calls: list[dict] = []

    async def fake_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        calls.append({"type_name": type_name, "model": model, "workspace": workspace, "prompt": prompt})
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "Verified", "evidence": ["pytest: 1 passed"], "unverified": []}
        return {"status": "DONE", "summary": "Done", "evidence": ["edited"], "unverified": []}

    phases: list[str] = []
    ns = _load_workflow_namespace(
        {
            "agent": fake_agent,
            "phase": phases.append,
            "log": lambda *a: None,
            "WORKSPACES": (str(repo),),
            "args": {"plan_path": "plan.md"},
        }
    )

    summary = ns["_workflow_summary"]
    assert summary["status"] == "PASS"
    assert len(summary["tasks"]) == 2
    assert phases == ["Task 1 — Implement Core", "Task 2 — Update Docs"]
    assert calls[0]["type_name"] == "paddock-implementer"
    assert calls[0]["model"] == "pro"
    assert "core-trap" in calls[0]["prompt"]
    assert calls[1]["type_name"] == "paddock-verifier"
    assert calls[1]["model"] == "pro"
    assert calls[2]["type_name"] == "paddock-generalist"
    assert calls[2]["model"] == "flash"


def test_retry_caps_two_impl_to_plan_and_plan_cap_escalation(tmp_path: Path) -> None:
    ns = _load_workflow_namespace()
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "### Task 1 — Hard Task\n- **Agent:** implementer\n- **Files:** a.py\n- **Scope:** X\n- **Acceptance:** Y\n",
        encoding="utf-8",
    )

    seq: list[str] = []

    async def fake_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        seq.append(type_name)
        if type_name == "paddock-planner":
            return {"status": "DONE", "summary": "Revised", "evidence": [], "unverified": []}
        if type_name == "paddock-verifier":
            return {"verdict": "FAIL: impl", "summary": "Still broken", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "Tried", "evidence": [], "unverified": []}

    res = _drive_coro(
        ns["run_build_loop"](
            plan_file,
            str(tmp_path),
            {},
            agent_fn=fake_agent,
            trap_loader=lambda *a: [],
        )
    )
    assert res["status"] == "ESCALATED: plan_cap"
    # 2x impl fail -> plan rev 1 -> 2x impl fail -> plan rev 2 -> 2x impl fail -> plan rev 3 hits cap
    assert seq.count("paddock-planner") == 2
    assert seq.count("paddock-verifier") == 6


def test_dispute_allowed_once_per_task_and_env_flaky_rerun(tmp_path: Path) -> None:
    ns = _load_workflow_namespace()
    plan_file = tmp_path / "plan.md"
    plan_file.write_text(
        "### Task 1 — Dispute & Env\n- **Agent:** implementer\n- **Files:** a.py\n- **Scope:** X\n- **Acceptance:** Y\n",
        encoding="utf-8",
    )

    # Case 1: First DISPUTE reaches verifier with dispute_evidence and PASSes
    seen_prompts: list[str] = []

    async def dispute_pass(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        seen_prompts.append(prompt or "")
        if type_name == "paddock-implementer":
            return {
                "status": "DISPUTE",
                "summary": "Check spec",
                "evidence": ["line 10"],
                "unverified": [],
                "dispute_evidence": "Spec allows X",
            }
        return {"verdict": "PASS", "summary": "Accepted dispute", "evidence": ["line 10"], "unverified": []}

    res1 = _drive_coro(
        ns["run_build_loop"](plan_file, str(tmp_path), {}, agent_fn=dispute_pass, trap_loader=lambda *a: [])
    )
    assert res1["status"] == "PASS"
    assert res1["tasks"][0]["dispute_used"] is True
    assert "Spec allows X" in seen_prompts[1]

    # Case 2: Second DISPUTE counts as FAIL: impl -> 3rd attempt hits 2x impl -> FAIL: plan -> ESCALATED: plan_cap
    worker_calls = 0

    async def double_dispute(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        nonlocal worker_calls
        if type_name == "paddock-planner":
            return {"status": "DONE", "summary": "Rev", "evidence": [], "unverified": []}
        if type_name == "paddock-verifier":
            return {"verdict": "FAIL: impl", "summary": "Rejected dispute", "evidence": [], "unverified": []}
        worker_calls += 1
        return {
            "status": "DISPUTE",
            "summary": "Dispute again",
            "evidence": [],
            "unverified": [],
            "dispute_evidence": "Again",
        }

    res2 = _drive_coro(
        ns["run_build_loop"](plan_file, str(tmp_path), {}, agent_fn=double_dispute, trap_loader=lambda *a: [])
    )
    assert res2["status"] == "ESCALATED: plan_cap"

    # Case 3: FAIL: env triggers one flaky rerun; PASS on rerun succeeds
    verdicts = iter(
        [
            {"verdict": "FAIL: env", "summary": "Flaky timeout", "evidence": [], "unverified": []},
            {"verdict": "PASS", "summary": "Passed on rerun", "evidence": ["pytest ok"], "unverified": []},
        ]
    )

    async def flaky_env(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        if type_name == "paddock-verifier":
            return next(verdicts)
        return {"status": "DONE", "summary": "Done", "evidence": [], "unverified": []}

    res3 = _drive_coro(
        ns["run_build_loop"](plan_file, str(tmp_path), {}, agent_fn=flaky_env, trap_loader=lambda *a: [])
    )
    assert res3["status"] == "PASS"

    # Case 4: Persistent FAIL: env escalates; FAIL: spec stops immediately
    async def persistent_env(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        if type_name == "paddock-verifier":
            return {"verdict": "FAIL: env", "summary": "Missing binary", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "Done", "evidence": [], "unverified": []}

    res4 = _drive_coro(
        ns["run_build_loop"](plan_file, str(tmp_path), {}, agent_fn=persistent_env, trap_loader=lambda *a: [])
    )
    assert res4["status"] == "ESCALATED: env"

    async def fail_spec(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        if type_name == "paddock-verifier":
            return {"verdict": "FAIL: spec", "summary": "Ambiguous auth", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "Done", "evidence": [], "unverified": []}

    res5 = _drive_coro(
        ns["run_build_loop"](plan_file, str(tmp_path), {}, agent_fn=fail_spec, trap_loader=lambda *a: [])
    )
    assert res5["status"] == "ESCALATED: spec"


def test_models_json_subagent_alias_precedence_and_args_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paddock_home = tmp_path / "paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin_root = str(REPO_ROOT / "platforms" / "antigravity")

    plan_file = repo / "plan.md"
    plan_file.write_text(
        """# Multi-Role Plan

### Task 1 — Lookup
- **Agent:** paddock-generalist
- **Files:** README.md
- **Scope:** Lookup docs.
- **Acceptance:** Done.

### Task 2 — Build Feature
- **Agent:** paddock-implementer
- **Files:** core/app.py
- **Scope:** Implement feature.
- **Acceptance:** Done.

### Task 3 — Style UI
- **Agent:** paddock-ui
- **Files:** ui/view.tsx
- **Scope:** Style screen.
- **Acceptance:** Done.
""",
        encoding="utf-8",
    )

    # Case 1: Concrete Gemini 4 entries with project > global > default precedence
    models.set_preset("budget", scope="global", cwd=repo, home=paddock_home)
    models.set_role("ui", "flagship", scope="project", cwd=repo, home=paddock_home)

    gemini_calls: list[tuple[str, str | None]] = []

    async def record_gemini(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        gemini_calls.append((type_name, model))
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "ok", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "ok", "evidence": [], "unverified": []}

    ns1 = _load_workflow_namespace(
        {
            "agent": record_gemini,
            "WORKSPACES": (str(repo),),
            "args": {"plan_path": "plan.md", "plugin_root": plugin_root},
        }
    )
    assert ns1["_workflow_summary"]["status"] == "PASS"
    assert gemini_calls == [
        ("paddock-generalist", "flash"),
        ("paddock-verifier", "flash"),
        ("paddock-implementer", "flash"),
        ("paddock-verifier", "flash"),
        ("paddock-ui", "inherit"),
        ("paddock-verifier", "flash"),
    ]

    # Case 2: Concrete Claude 5.5 entries (anthropic provider) + project overrides + Args.models overlay
    models.reset_config(scope="all", cwd=repo, home=paddock_home)
    models.set_preset("quality", scope="global", cwd=repo, home=paddock_home)
    models.set_provider("antigravity", "anthropic", scope="global", cwd=repo, home=paddock_home)
    models.set_override("antigravity", "generalist", model="flash_lite", scope="project", cwd=repo, home=paddock_home)
    models.set_role("implementer", "workhorse", scope="project", cwd=repo, home=paddock_home)

    claude_calls: list[tuple[str, str | None]] = []

    async def record_claude(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        claude_calls.append((type_name, model))
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "ok", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "ok", "evidence": [], "unverified": []}

    ns2 = _load_workflow_namespace(
        {
            "agent": record_claude,
            "WORKSPACES": (str(repo),),
            "args": {
                "plan_path": "plan.md",
                "plugin_root": plugin_root,
                "models": {"implementer": "flash", "paddock-verifier": "pro", "ui": ""},
            },
        }
    )
    assert ns2["_workflow_summary"]["status"] == "PASS"
    assert claude_calls == [
        ("paddock-generalist", "flash_lite"),
        ("paddock-verifier", "pro"),
        ("paddock-implementer", "flash"),
        ("paddock-verifier", "pro"),
        ("paddock-ui", "pro"),
        ("paddock-verifier", "pro"),
    ]

    # Base resolution (before Args.models overlay) maps claude-opus-5-5 -> inherit and claude-sonnet-5-5 -> pro
    base_models = ns2["load_models_for_workflow"](str(repo), {"plugin_root": plugin_root})
    assert base_models == {
        "paddock-generalist": "flash_lite",
        "paddock-implementer": "pro",
        "paddock-ui": "pro",
        "paddock-planner": "inherit",
        "paddock-verifier": "inherit",
    }


def test_corrupt_models_json_falls_back_to_default_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paddock_home = tmp_path / "paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin_root = str(REPO_ROOT / "platforms" / "antigravity")

    global_cfg = models.config_path("global", repo, home=paddock_home)
    global_cfg.parent.mkdir(parents=True, exist_ok=True)
    global_cfg.write_text("{corrupt json", encoding="utf-8")

    project_cfg = models.config_path("project", repo, home=paddock_home)
    project_cfg.parent.mkdir(parents=True, exist_ok=True)
    project_cfg.write_text('{"schema_version": 99}', encoding="utf-8")

    plan_file = repo / "plan.md"
    _write_sample_plan(plan_file)

    calls: list[tuple[str, str | None]] = []

    async def fake_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        calls.append((type_name, model))
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "ok", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "ok", "evidence": [], "unverified": []}

    ns = _load_workflow_namespace(
        {
            "agent": fake_agent,
            "WORKSPACES": (str(repo),),
            "args": {"plan_path": "plan.md", "plugin_root": plugin_root},
        }
    )
    assert ns["_workflow_summary"]["status"] == "PASS"
    assert calls == [
        ("paddock-implementer", "pro"),
        ("paddock-verifier", "pro"),
        ("paddock-generalist", "flash"),
        ("paddock-verifier", "pro"),
    ]

    # Empty loader result also falls back cleanly to DEFAULT_MODELS via _drive_coro
    loop_calls: list[tuple[str, str | None]] = []

    async def fake_loop_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        loop_calls.append((type_name, model))
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "ok", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "ok", "evidence": [], "unverified": []}

    res = _drive_coro(
        ns["run_build_loop"](
            plan_file,
            str(repo),
            {},
            agent_fn=fake_loop_agent,
            trap_loader=lambda *a: [],
            model_loader=lambda *a: {},
        )
    )
    assert res["status"] == "PASS"
    assert loop_calls == [
        ("paddock-implementer", "pro"),
        ("paddock-verifier", "pro"),
        ("paddock-generalist", "flash"),
        ("paddock-verifier", "pro"),
    ]


def _init_git_repo_and_worktree(base_dir: Path, slug: str = "wt-wf") -> tuple[Path, Path]:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    wt = repo / ".worktrees" / slug
    exclude_file = repo / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing_excl = exclude_file.read_text(encoding="utf-8") if exclude_file.is_file() else ""
    if ".worktrees/" not in existing_excl:
        exclude_file.write_text(existing_excl + ".worktrees/\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-b", f"feat/{slug}", str(wt)],
        check=True,
        capture_output=True,
    )
    return repo, wt


def _create_workflow_mock_dsh(bin_dir: Path, state_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    state_dir.mkdir(parents=True, exist_ok=True)
    py_path = bin_dir / "mock_dsh_wf.py"
    py_path.write_text(
        f"""
import json
import os
import pathlib
import sys

STATE_DIR = pathlib.Path({json.dumps(str(state_dir))})
args = sys.argv[1:]
if "--help" in args:
    print("usage: dsh\\n  --profile <name>\\n  --patch <file>\\n  --model <model>\\n  --effort <effort>")
    sys.exit(0)

prompt = sys.stdin.read() if args and args[-1] == "-" else (args[-1] if args else "")
inv_file = STATE_DIR / "invocations.jsonl"
with inv_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cwd": str(pathlib.Path.cwd().resolve()), "args": args, "prompt": prompt}}) + "\\n")

count_file = STATE_DIR / "count.txt"
count = int(count_file.read_text(encoding="utf-8")) + 1 if count_file.is_file() else 1
count_file.write_text(str(count), encoding="utf-8")

mode = os.environ.get("WF_MOCK_DSH_MODE", "edit")
if mode == "always_fail":
    print("persistent runner failure", file=sys.stderr)
    sys.exit(1)
if mode == "flaky_once" and count == 1:
    print("transient runner failure", file=sys.stderr)
    sys.exit(1)

target_rel = os.environ.get("WF_MOCK_DSH_TARGET", "src/feature.py")
target = pathlib.Path(target_rel)
target.parent.mkdir(parents=True, exist_ok=True)
target.write_text(f"generated_call={{count}}\\n", encoding="utf-8")
print("OK")
sys.exit(0)
""".lstrip("\n"),
        encoding="utf-8",
    )
    if os.name == "nt":
        shim = bin_dir / "dsh.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_path}" %*\r\n', encoding="utf-8")
        return shim
    shim = bin_dir / "dsh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_path}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


def test_build_plan_mock_dsh_worktree_confinement_gate2_verifier_and_git_routing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    paddock_home = tmp_path / "paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(paddock_home))
    monkeypatch.setenv("SVISOR_API_KEY", "sk-wf-secret-value-999")
    monkeypatch.setenv("WF_MOCK_DSH_MODE", "edit")
    monkeypatch.setenv("WF_MOCK_DSH_TARGET", "src/feature.py")

    repo, wt = _init_git_repo_and_worktree(tmp_path)
    state_dir = tmp_path / "dsh_state"
    mock_dsh = _create_workflow_mock_dsh(tmp_path / "bin", state_dir)

    models.runner_add(
        "svisor-dsh",
        adapter="dsh",
        binary=str(mock_dsh),
        api_key_env="SVISOR_API_KEY",
        allow_git_mode=False,
        on_error="block",
        scope="global",
        cwd=wt,
        home=paddock_home,
    )
    models.set_override(
        "antigravity",
        "implementer",
        runner="svisor-dsh",
        model="allard-flash",
        effort="medium",
        scope="project",
        cwd=wt,
        home=paddock_home,
    )

    plan_file = wt / "docs" / "plans" / "feat.md"
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(
        """# Feature Plan

### Task 1 — Implement Feature
- **Agent:** paddock-implementer
- **Files:** src/feature.py
- **Scope:** Add feature inside worktree.
- **Acceptance:** `python -m pytest -q` passes.

### Task 2 — Commit Changes
- **Agent:** paddock-implementer
- **Files:** src/feature.py
- **Scope:** Mode: git commit feature changes with intent only.
- **Acceptance:** Changes committed cleanly.
""",
        encoding="utf-8",
    )

    # Gate 2 compatibility: unapproved worktree plan denied, approved worktree plan allowed
    t_user = datetime.datetime(2026, 11, 30, 12, 0, 0, tzinfo=datetime.timezone.utc)
    t_past = t_user.timestamp() - 60.0
    t_future = t_user.timestamp() + 60.0
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": t_user.isoformat().replace("+00:00", "Z"),
                "content": "go",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(plan_file, (t_future, t_future))
    deny_gate2 = agy_hooks.handle_pre_tool_use(
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "transcriptPath": str(transcript),
            "toolCall": {
                "name": "run_workflow",
                "args": {
                    "ScriptPath": "workflows/build_plan.py",
                    "Args": {"worktree": str(wt), "plan_path": "docs/plans/feat.md"},
                },
            },
        }
    )
    assert deny_gate2["decision"] == "deny" and "Approval Gate 2" in deny_gate2["reason"]

    os.utime(plan_file, (t_past, t_past))
    allow_gate2 = agy_hooks.handle_pre_tool_use(
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "transcriptPath": str(transcript),
            "toolCall": {
                "name": "run_workflow",
                "args": {
                    "ScriptPath": "workflows/build_plan.py",
                    "Args": {"worktree": str(wt), "plan_path": "docs/plans/feat.md"},
                },
            },
        }
    )
    assert allow_gate2 == {"decision": "allow"}

    agent_calls: list[dict] = []

    async def fake_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        agent_calls.append({"type_name": type_name, "model": model, "workspace": workspace, "prompt": prompt or ""})
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "Verified", "evidence": ["checked"], "unverified": []}
        return {"status": "DONE", "summary": "Committed", "evidence": ["git ok"], "unverified": []}

    ns = _load_workflow_namespace(
        {
            "agent": fake_agent,
            "WORKSPACES": (str(repo),),
            "args": {
                "worktree": str(wt),
                "plan_path": "docs/plans/feat.md",
                "plugin_root": str(REPO_ROOT / "platforms" / "antigravity"),
            },
        }
    )

    summary = ns["_workflow_summary"]
    assert summary["status"] == "PASS"
    assert [t["task"] for t in summary["tasks"]] == [
        "Task 1 — Implement Feature",
        "Task 2 — Commit Changes",
    ]

    # Mock dsh ran only once (Task 1); Task 2 (Mode: git, allow_git_mode=false) routed natively to agent_fn
    invocations = [
        json.loads(line)
        for line in (state_dir / "invocations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(invocations) == 1
    assert Path(invocations[0]["cwd"]).resolve() == wt.resolve()
    assert "--model" in invocations[0]["args"] and "allard-flash" in invocations[0]["args"]

    # Args.worktree confinement: edited file lives only inside wt, main checkout stays clean
    assert (wt / "src" / "feature.py").is_file()
    assert not (repo / "src" / "feature.py").exists()
    main_status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert main_status.stdout.strip() == ""

    # Verifier received WORKER_SCHEMA fields + changed_files; Task 2 went through native paddock-implementer
    assert [c["type_name"] for c in agent_calls] == [
        "paddock-verifier",
        "paddock-implementer",
        "paddock-verifier",
    ]
    verifier_1_prompt = agent_calls[0]["prompt"]
    assert "Worker reported (DONE):" in verifier_1_prompt
    assert "Worker evidence:" in verifier_1_prompt
    assert "runner=svisor-dsh" in verifier_1_prompt
    assert "log_path=" in verifier_1_prompt
    assert 'Worker changed_files: ["src/feature.py"]' in verifier_1_prompt
    assert str(wt) in verifier_1_prompt

    assert agent_calls[1]["model"] == "pro"
    assert "Mode: git" in agent_calls[1]["prompt"]

    # Runner log exists and redacts SVISOR_API_KEY
    logs = list((paddock_home / "logs" / "runners").glob("*-implementer.log"))
    assert len(logs) == 1
    assert "sk-wf-secret-value-999" not in logs[0].read_text(encoding="utf-8")

    # Plan path outside Args.worktree is rejected without executing mock dsh
    outside_plan = repo / "docs" / "plans" / "outside.md"
    outside_plan.parent.mkdir(parents=True, exist_ok=True)
    outside_plan.write_text(
        "### Task 1 — Outside\n- **Agent:** paddock-implementer\n- **Files:** src/feature.py\n",
        encoding="utf-8",
    )
    escaped_res = ns["default_runner_fn"](
        platform="antigravity",
        role="implementer",
        cwd=str(wt),
        prompt="Run outside",
        plan_path=outside_plan,
        args_dict={"worktree": str(wt), "plugin_root": str(REPO_ROOT / "platforms" / "antigravity")},
    )
    assert escaped_res["status"] == "BLOCKED: env"
    assert "escapes working directory" in escaped_res["summary"]
    invocations_after = [
        json.loads(line)
        for line in (state_dir / "invocations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(invocations_after) == 1


def test_build_plan_external_runner_fallback_native_and_blocked_env_retry_escalation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plugin_root = str(REPO_ROOT / "platforms" / "antigravity")

    # 1. FALLBACK_NATIVE (on_error=fallback_native + missing API key) hands off transparently to agent_fn
    fb_home = tmp_path / "fb_paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(fb_home))
    monkeypatch.delenv("MISSING_WORKFLOW_KEY", raising=False)
    fb_repo, fb_wt = _init_git_repo_and_worktree(tmp_path / "case_fb")
    fb_state = tmp_path / "fb_state"
    fb_dsh = _create_workflow_mock_dsh(tmp_path / "fb_bin", fb_state)

    models.runner_add(
        "fb-dsh",
        adapter="dsh",
        binary=str(fb_dsh),
        api_key_env="MISSING_WORKFLOW_KEY",
        on_error="fallback_native",
        scope="global",
        cwd=fb_wt,
        home=fb_home,
    )
    models.set_override(
        "antigravity",
        "implementer",
        runner="fb-dsh",
        model="allard-flash",
        scope="project",
        cwd=fb_wt,
        home=fb_home,
    )
    fb_plan = fb_wt / "docs" / "plans" / "fb.md"
    fb_plan.parent.mkdir(parents=True, exist_ok=True)
    fb_plan.write_text(
        "### Task 1 — Fallback Task\n- **Agent:** paddock-implementer\n- **Files:** src/a.py\n- **Scope:** Do X.\n- **Acceptance:** Pass.\n",
        encoding="utf-8",
    )

    fb_calls: list[tuple[str, str | None]] = []

    async def fb_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        fb_calls.append((type_name, model))
        if type_name == "paddock-verifier":
            return {"verdict": "PASS", "summary": "Verified fallback", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "Native fallback done", "evidence": ["native"], "unverified": []}

    ns_fb = _load_workflow_namespace(
        {
            "agent": fb_agent,
            "WORKSPACES": (str(fb_repo),),
            "args": {"worktree": str(fb_wt), "plan_path": "docs/plans/fb.md", "plugin_root": plugin_root},
        }
    )
    assert ns_fb["_workflow_summary"]["status"] == "PASS"
    assert fb_calls == [("paddock-implementer", "pro"), ("paddock-verifier", "pro")]
    assert not (fb_state / "invocations.jsonl").exists()

    # 2. BLOCKED: env retries once (1/1) and succeeds on retry
    retry_home = tmp_path / "retry_paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(retry_home))
    monkeypatch.setenv("SVISOR_API_KEY", "sk-retry-secret")
    monkeypatch.setenv("WF_MOCK_DSH_MODE", "flaky_once")
    monkeypatch.setenv("WF_MOCK_DSH_TARGET", "src/retry_ok.py")
    retry_repo, retry_wt = _init_git_repo_and_worktree(tmp_path / "case_retry")
    retry_state = tmp_path / "retry_state"
    retry_dsh = _create_workflow_mock_dsh(tmp_path / "retry_bin", retry_state)

    models.runner_add(
        "retry-dsh",
        adapter="dsh",
        binary=str(retry_dsh),
        api_key_env="SVISOR_API_KEY",
        on_error="block",
        scope="global",
        cwd=retry_wt,
        home=retry_home,
    )
    models.set_override(
        "antigravity",
        "implementer",
        runner="retry-dsh",
        model="allard-flash",
        scope="project",
        cwd=retry_wt,
        home=retry_home,
    )
    retry_plan = retry_wt / "docs" / "plans" / "retry.md"
    retry_plan.parent.mkdir(parents=True, exist_ok=True)
    retry_plan.write_text(
        "### Task 1 — Flaky Env Task\n- **Agent:** paddock-implementer\n- **Files:** src/retry_ok.py\n- **Scope:** Do Y.\n- **Acceptance:** Pass.\n",
        encoding="utf-8",
    )

    retry_verifier_prompts: list[str] = []
    retry_agent_types: list[str] = []

    async def retry_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        retry_agent_types.append(type_name)
        if type_name == "paddock-verifier":
            retry_verifier_prompts.append(prompt or "")
            return {"verdict": "PASS", "summary": "Verified after retry", "evidence": [], "unverified": []}
        return {"status": "DONE", "summary": "Should not run native", "evidence": [], "unverified": []}

    ns_retry = _load_workflow_namespace(
        {
            "agent": retry_agent,
            "WORKSPACES": (str(retry_repo),),
            "args": {"worktree": str(retry_wt), "plan_path": "docs/plans/retry.md", "plugin_root": plugin_root},
        }
    )
    assert ns_retry["_workflow_summary"]["status"] == "PASS"
    assert retry_agent_types == ["paddock-verifier"]
    assert 'Worker changed_files: ["src/retry_ok.py"]' in retry_verifier_prompts[0]
    retry_invs = [
        json.loads(line)
        for line in (retry_state / "invocations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(retry_invs) == 2
    assert "Environment retry (1/1):" in retry_invs[1]["prompt"]

    # 3. Persistent BLOCKED: env escalates to ESCALATED: env after 1/1 retry
    esc_home = tmp_path / "esc_paddock"
    monkeypatch.setenv("PADDOCK_HOME", str(esc_home))
    monkeypatch.setenv("WF_MOCK_DSH_MODE", "always_fail")
    esc_repo, esc_wt = _init_git_repo_and_worktree(tmp_path / "case_esc")
    esc_state = tmp_path / "esc_state"
    esc_dsh = _create_workflow_mock_dsh(tmp_path / "esc_bin", esc_state)

    models.runner_add(
        "esc-dsh",
        adapter="dsh",
        binary=str(esc_dsh),
        api_key_env="SVISOR_API_KEY",
        on_error="block",
        scope="global",
        cwd=esc_wt,
        home=esc_home,
    )
    models.set_override(
        "antigravity",
        "implementer",
        runner="esc-dsh",
        model="allard-flash",
        scope="project",
        cwd=esc_wt,
        home=esc_home,
    )
    esc_plan = esc_wt / "docs" / "plans" / "esc.md"
    esc_plan.parent.mkdir(parents=True, exist_ok=True)
    esc_plan.write_text(
        "### Task 1 — Persistent Failure\n- **Agent:** paddock-implementer\n- **Files:** src/fail.py\n- **Scope:** Do Z.\n- **Acceptance:** Pass.\n",
        encoding="utf-8",
    )

    esc_calls: list[str] = []

    async def esc_agent(prompt=None, schema=None, role=None, type_name="self", workspace="inherit", model=None):
        esc_calls.append(type_name)
        return {"verdict": "PASS", "summary": "Should not run", "evidence": [], "unverified": []}

    ns_esc = _load_workflow_namespace(
        {
            "agent": esc_agent,
            "WORKSPACES": (str(esc_repo),),
            "args": {"worktree": str(esc_wt), "plan_path": "docs/plans/esc.md", "plugin_root": plugin_root},
        }
    )
    assert ns_esc["_workflow_summary"]["status"] == "ESCALATED: env"
    assert esc_calls == []
    esc_invs = [
        json.loads(line)
        for line in (esc_state / "invocations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(esc_invs) == 2
