"""Stage 3: run agents on valid tasks and score them.

Per task and agent:
  1. Agent workspace: `git archive` of the base commit, `git init` + one
     commit (no history, remotes or tags to reach the fix), no fix-commit test
     files. Install, write the prompt, run the agent.
  2. Capture the model patch: `git add -A && git diff --cached HEAD`,
     excluding the task's test files.
  3. Evaluate in a NEW workspace: base tree + model patch + fix-commit test
     files, install, run the test files once.
     resolved = every fail_to_pass and every pass_to_pass test passes.
"""
from __future__ import annotations

import shlex
from datetime import datetime, timezone
from pathlib import Path

from . import models
from .agents import Agent, AgentOutcome, format_run, get_agent, render_prompt
from .models import Config, RepoConfig, Result, Task, run_artifact_name
from .sandbox import RunResult, Sandbox, default_sandbox, export_tree, init_single_commit, overlay_files
from .validate import PASSED, SideFailed, _exists_at, install, run_tests


class TextLog:
    """Collects subprocess output into one text log (duck-types validate.Log)."""

    def __init__(self, parts: list[str] | None = None, prefix: str = ""):
        self.parts = parts if parts is not None else []
        self.prefix = prefix

    def child(self, prefix: str) -> "TextLog":
        return TextLog(self.parts, prefix)

    def add(self, step: str, r: RunResult) -> None:
        self.parts.append(format_run(f"{self.prefix} {step}".strip(), r))

    def note(self, text: str) -> None:
        self.parts.append(f"===== {text}\n")

    def text(self) -> str:
        return "".join(self.parts)


def runnable_test_files(task: Task, repo: Path, cfg: RepoConfig) -> list[str]:
    return [f for f in task.test_files if cfg.profile.is_runnable_test_file(f) and _exists_at(repo, task.fix_commit, f)]


def capture_patch(sb: Sandbox, ws, test_files: list[str]) -> tuple[str, RunResult]:
    excludes = " ".join(shlex.quote(f":(exclude){f}") for f in test_files)
    cmd = f"git add -A && git diff --cached --binary HEAD -- . {excludes}"
    r = sb.run(cmd, ws.workspace, sb.env(ws), timeout=120)
    return (r.stdout if r.exit_code == 0 else ""), r


# ---------------------------------------------------------------- phases


def run_agent_phase(sb: Sandbox, repo: Path, task: Task, agent: Agent, cfg: RepoConfig, log: TextLog) -> tuple[AgentOutcome, str]:
    """Prepare the history-free workspace, run the agent, return (outcome, model patch)."""
    with sb.workspace() as ws:
        export_tree(repo, task.base_commit, ws.workspace)
        init_single_commit(ws.workspace)
        install(sb, ws, cfg, log.child("setup"))  # raises SideFailed
        ws.prompt_file.write_text(render_prompt(task, ws))
        outcome = agent.act(sb, ws, task)
        patch, r = capture_patch(sb, ws, task.test_files)
        log.add("capture patch", RunResult(r.cmd, r.exit_code, f"<{len(patch)} bytes>", r.stderr, r.duration_s, r.timed_out))
        return outcome, patch


def evaluate_patch(sb: Sandbox, repo: Path, task: Task, patch: str, cfg: RepoConfig, log: TextLog) -> dict[str, str]:
    """Fresh workspace: base + patch + fix-commit tests. Returns test outcomes.
    Raises SideFailed("patch_apply_failed") if the patch does not apply."""
    with sb.workspace() as ws:
        export_tree(repo, task.base_commit, ws.workspace)
        init_single_commit(ws.workspace)
        if patch.strip():
            pfile = ws.task_dir / "model.patch"
            pfile.write_text(patch)
            r = sb.run(f"git apply --whitespace=nowarn {shlex.quote(str(pfile))}", ws.workspace, sb.env(ws), timeout=120)
            log.add("eval apply patch", r)
            if r.exit_code != 0:
                raise SideFailed("patch_apply_failed")
        overlay_files(repo, task.fix_commit, task.test_files, ws.workspace)
        env = install(sb, ws, cfg, log.child("eval"))
        return run_tests(sb, ws, env, cfg, runnable_test_files(task, repo, cfg), log.child("eval"), "tests")


def score(result: Result, task: Task, outcomes: dict[str, str]) -> None:
    result.f2p_total, result.p2p_total = len(task.fail_to_pass), len(task.pass_to_pass)
    result.f2p_passed = sum(outcomes.get(t) == PASSED for t in task.fail_to_pass)
    result.p2p_passed = sum(outcomes.get(t) == PASSED for t in task.pass_to_pass)
    result.resolved = result.f2p_total > 0 and result.f2p_passed == result.f2p_total and result.p2p_passed == result.p2p_total


def run_one(sb: Sandbox, repo: Path, task: Task, agent: Agent, cfg: RepoConfig, run_id: str, run_dir: Path) -> Result:
    result = Result(run_id=run_id, task_id=task.task_id, agent=agent.name)
    result.f2p_total, result.p2p_total = len(task.fail_to_pass), len(task.pass_to_pass)
    name = run_artifact_name(task.task_id, agent.name)
    agent_log, eval_log = TextLog(), TextLog()
    try:
        outcome, patch = run_agent_phase(sb, repo, task, agent, cfg, agent_log)
        agent_log.parts.append(outcome.log)
        result.model_patch = patch
        result.duration_s = round(outcome.duration_s, 2)
        result.timed_out = outcome.timed_out
        result.exit_code = outcome.exit_code
        result.cost_usd, result.tokens, result.turns = outcome.cost_usd, outcome.tokens, outcome.turns
        result.error = outcome.error
        score(result, task, evaluate_patch(sb, repo, task, patch, cfg, eval_log))
    except SideFailed as e:
        result.error = f"{e.reason}{': ' + e.detail if e.detail else ''}"
        result.resolved = False
    except Exception as e:  # noqa: BLE001 - one broken task must not stop the run
        result.error = f"harness error: {type(e).__name__}: {e}"
        result.resolved = False

    (run_dir / "patches").mkdir(parents=True, exist_ok=True)
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "patches" / f"{name}.diff").write_text(result.model_patch)
    (run_dir / "logs" / f"{name}.log").write_text(agent_log.text())
    (run_dir / "logs" / f"{name}.eval.log").write_text(eval_log.text())
    result.patch_path = f"patches/{name}.diff"
    result.log_path = f"logs/{name}.log"
    return result


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def run_agents(
    agent_names: list[str], limit: int = 10, config: Config | None = None, sb: Sandbox | None = None
) -> Path:
    """Run each agent on up to `limit` valid tasks (newest first). Results are
    appended to results.jsonl as they finish, so a stopped run keeps its progress."""
    config = config or models.load_config()
    agents = [get_agent(n, config) for n in agent_names]  # fail fast on unknown names
    sb = sb or default_sandbox()
    repo = Path(models.RepoMeta.load().path)
    tasks = models.load_tasks(models.STATUS_VALID)[:limit]
    if not tasks:
        raise RuntimeError("no valid tasks: run `rewind validate` first")
    run_id = new_run_id()
    run_dir = models.runs_dir() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "results.jsonl").open("a") as fh:
        for task in tasks:
            for agent in agents:
                r = run_one(sb, repo, task, agent, config.repo, run_id, run_dir)
                fh.write(r.to_json() + "\n")
                fh.flush()
                status = "TIMEOUT" if r.timed_out else ("PASS" if r.resolved else "FAIL")
                extra = f" ({r.error})" if r.error else ""
                print(f"  {task.task_id} {agent.name}: {status} f2p {r.f2p_passed}/{r.f2p_total} "
                      f"p2p {r.p2p_passed}/{r.p2p_total} {r.duration_s:.0f}s{extra}", flush=True)
    return run_dir
