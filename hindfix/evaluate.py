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

import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import models
from .agents import BUILTIN, Agent, AgentOutcome, format_run, get_agent, render_prompt
from .hints import build_hints, render_hints_prompt
from .models import Config, LanguageProfile, RepoConfig, Result, Task, run_artifact_name
from .sandbox import (
    RunResult,
    Sandbox,
    default_sandbox,
    export_tree,
    host_git,
    init_single_commit,
    overlay_files,
    host_dir,
    reap_workspace,
    write_fresh,
    write_home_files,
)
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


@dataclass
class Captured:
    patch: bytes = b""
    flags: list[str] = field(default_factory=list)
    error: str | None = None


def capture_patch(ws, base_sha: str, profile: LanguageProfile, task_files: list[str]) -> Captured:
    """Diff the agent's workspace against the recorded base commit with the
    host's git, as bytes (no truncation, no decoding). Test files and
    test-harness files are dropped (flagged); packaging config is kept but flagged."""
    cap = Captured()
    r = host_git(ws.workspace, "add", "-A")
    if r.returncode != 0:
        cap.error = f"patch capture failed: git add: {r.stderr.decode(errors='replace').strip()[:200]}"
        return cap
    r = host_git(ws.workspace, "diff", "--cached", "--name-only", "-z", "--no-renames", base_sha)
    if r.returncode != 0:
        cap.error = f"patch capture failed: git diff: {r.stderr.decode(errors='replace').strip()[:200]}"
        return cap
    changed = [p for p in r.stdout.decode(errors="surrogateescape").split("\0") if p]
    keep = []
    for p in changed:
        if p in task_files or profile.is_protected_file(p) or profile.is_dependency_path(p):
            cap.flags.append(f"excluded:{p}")
        else:
            keep.append(p)
            if profile.is_config_file(p):
                cap.flags.append(f"touched:{p}")
    if keep:
        out = host_dir(ws) / "model.patch"  # not in /task: the container can write there
        r = host_git(ws.workspace, "diff", "--cached", "--binary", "--no-renames", f"--output={out}",
                     base_sha, "--", *keep)
        if r.returncode != 0:
            cap.error = f"patch capture failed: {r.stderr.decode(errors='replace').strip()[:200]}"
            return cap
        cap.patch = out.read_bytes()
    return cap


def changed_protected_files(ws, profile: LanguageProfile, restored: list[str]) -> list[str]:
    """Test files and test-harness files that differ from the last snapshot
    commit (modified, deleted, new, or new-but-gitignored), other than the
    fix-commit test files hindfix restored itself, and dependency dirs
    (node_modules) that the install step fills."""
    r = host_git(ws.workspace, "status", "--porcelain", "-z", "--no-renames",
                 "--untracked-files=all", "--ignored")
    if r.returncode != 0:
        raise SideFailed("workspace_tampered", "could not check the workspace: "
                         + r.stderr.decode(errors="replace").strip()[:200])
    allowed = set(restored)
    out = []
    for entry in r.stdout.decode(errors="surrogateescape").split("\0"):
        path = entry[3:]
        if (path and path not in allowed and profile.is_protected_file(path)
                and not profile.is_dependency_path(path)):
            out.append(path)
    return sorted(out)


def _head(ws) -> str:
    r = host_git(ws.workspace, "rev-parse", "HEAD")
    if r.returncode != 0:
        raise RuntimeError("could not read the workspace base commit")
    return r.stdout.decode().strip()


# ---------------------------------------------------------------- phases


def run_agent_phase(
    sb: Sandbox, repo: Path, task: Task, agent: Agent, cfg: RepoConfig, log: TextLog, hints: bool = False
) -> tuple[AgentOutcome, Captured]:
    """Prepare the history-free workspace, run the agent, capture its patch."""
    acfg = getattr(agent, "cfg", None)  # shell agents; built-ins have no setup
    image_setup = (*acfg.docker_setup, *acfg.setup) if acfg else ()
    # the proxy holds the agent's credential where the backend can (docker allowlist);
    # elsewhere the agent gets the real value, as its env says
    inject = agent.inject if sb.injects else None
    with sb.workspace(image_setup=image_setup, **({"intercept": inject.hosts} if inject else {})) as ws:
        export_tree(repo, task.base_commit, ws.workspace)
        init_single_commit(ws.workspace)
        base_sha = _head(ws)  # recorded before the agent can touch .git
        install(sb, ws, cfg, log.child("setup"))  # raises SideFailed
        if hints:
            prompt = render_hints_prompt(task, ws.agent_path, build_hints(task, repo, cfg.profile))
        else:
            prompt = render_prompt(task, ws, cfg.profile)
        write_fresh(ws.prompt_file, prompt.encode())
        # docker allowlist: the agent's own API host(s), registries only if it opted in
        sb.set_phase(ws, "agent", hosts=agent.allow_hosts, registries=agent.registries,
                     **({"inject": inject} if inject else {}))
        # home_files (e.g. a subscription login): read from the host now, written
        # into this workspace's temp HOME only, after install, before the agent.
        # Never into the image or the workspace tree; gone with the HOME.
        files = agent.home_files()
        if files:
            sb.reap(ws)  # nothing left over from install may be around to read them
            write_home_files(ws.home, files)
            log.note(f"home_files: {', '.join(files)} copied into HOME")  # names only, never content
        outcome = agent.act(sb, ws, task)
        reaped = sb.reap(ws)  # nothing may keep running past the agent phase
        hit = next((s.limit for s in outcome.steps if s.limit), None)
        if hit:
            # a full workspace is not captured: `git add` would copy what filled it
            msg = f"{hit}: the agent's workspace reached the sandbox disk limit; patch not captured"
            outcome.error = msg
            log.note(msg)
            return outcome, Captured(error=msg)
        cap = capture_patch(ws, base_sha, cfg.profile, task.test_files)
        if reaped:
            cap.flags.append(f"reaped:{len(reaped)}")
        log.note(f"captured patch: {len(cap.patch)} bytes; flags: {', '.join(cap.flags) or 'none'}"
                 + (f"; {cap.error}" if cap.error else ""))
        return outcome, cap


def evaluate_patch(sb: Sandbox, repo: Path, task: Task, patch: bytes, cfg: RepoConfig, log: TextLog) -> dict[str, str]:
    """Fresh workspace: base + patch, install, THEN the fix-commit test files
    (so install-time code can't rewrite them), then an integrity check right
    before the tests run. Returns test outcomes.
    Raises SideFailed(patch_apply_failed | workspace_tampered | install_failed | timeout)."""
    with sb.workspace() as ws:
        export_tree(repo, task.base_commit, ws.workspace)
        init_single_commit(ws.workspace)
        if patch.strip():
            pfile = host_dir(ws) / "model.patch"
            write_fresh(pfile, patch)
            r = host_git(ws.workspace, "apply", "--whitespace=nowarn", str(pfile))
            log.note(f"eval apply patch: exit {r.returncode} {r.stderr.decode(errors='replace').strip()}")
            if r.returncode != 0:
                raise SideFailed("patch_apply_failed")
        # Snapshot base + patch BEFORE install. Install may run packaging code from
        # the patch; whatever it does to source files the patch could have done
        # directly, but test files and test-harness files are off limits to a
        # patch, so they are off limits to its install step too.
        host_git(ws.workspace, "add", "-A")
        host_git(ws.workspace, "commit", "-q", "--no-verify", "--allow-empty", "-m", "eval")
        env = install(sb, ws, cfg, log.child("eval"))
        overlay_files(repo, task.fix_commit, task.test_files, ws.workspace)
        tampered = changed_protected_files(ws, cfg.profile, task.test_files)
        if tampered:
            raise SideFailed("workspace_tampered", "changed during install: " + ", ".join(tampered[:5]))
        return run_tests(sb, ws, env, cfg, runnable_test_files(task, repo, cfg), log.child("eval"), "tests")


def score(result: Result, task: Task, outcomes: dict[str, str]) -> None:
    result.f2p_total, result.p2p_total = len(task.fail_to_pass), len(task.pass_to_pass)
    result.f2p_passed = sum(outcomes.get(t) == PASSED for t in task.fail_to_pass)
    result.p2p_passed = sum(outcomes.get(t) == PASSED for t in task.pass_to_pass)
    result.resolved = result.f2p_total > 0 and result.f2p_passed == result.f2p_total and result.p2p_passed == result.p2p_total


def run_one(
    sb: Sandbox, repo: Path, task: Task, agent: Agent, cfg: RepoConfig, run_id: str, run_dir: Path, hints: bool = False
) -> Result:
    # with hints the result is scored as a separate entrant, e.g. claude+hints
    result = Result(run_id=run_id, task_id=task.task_id, agent=agent.name + ("+hints" if hints else ""),
                    sandbox=sb.name, runtime=getattr(sb, "runtime", "default"))
    result.f2p_total, result.p2p_total = len(task.fail_to_pass), len(task.pass_to_pass)
    name = run_artifact_name(task.task_id, result.agent)
    agent_log, eval_log = TextLog(), TextLog()
    patch = b""
    try:
        outcome, cap = run_agent_phase(sb, repo, task, agent, cfg, agent_log, hints)
        agent_log.parts.append(outcome.log)
        patch = cap.patch
        result.model_patch = patch.decode("utf-8", errors="replace")
        result.flags = cap.flags
        result.duration_s = round(outcome.duration_s, 2)
        result.timed_out = outcome.timed_out
        result.exit_code = outcome.exit_code
        result.cost_usd, result.tokens, result.turns = outcome.cost_usd, outcome.tokens, outcome.turns
        result.tokens_in, result.tokens_cached, result.tokens_out = (outcome.tokens_in, outcome.tokens_cached,
                                                                     outcome.tokens_out)
        result.error = outcome.error or cap.error
        if cap.error is None:
            score(result, task, evaluate_patch(sb, repo, task, patch, cfg, eval_log))
    except SideFailed as e:
        result.error = f"{e.reason}{': ' + e.detail if e.detail else ''}"
        result.resolved = False
    except Exception as e:  # noqa: BLE001 - one broken task must not stop the run
        result.error = f"harness error: {type(e).__name__}: {e}"
        result.resolved = False

    try:
        (run_dir / "patches").mkdir(parents=True, exist_ok=True)
        (run_dir / "logs").mkdir(parents=True, exist_ok=True)
        (run_dir / "patches" / f"{name}.diff").write_bytes(patch)
        (run_dir / "logs" / f"{name}.log").write_text(agent_log.text(), errors="replace")
        (run_dir / "logs" / f"{name}.eval.log").write_text(eval_log.text(), errors="replace")
        result.patch_path = f"patches/{name}.diff"
        result.log_path = f"logs/{name}.log"
    except OSError as e:
        result.error = result.error or f"harness error: writing artifacts: {e}"
    return result


class UnsafeLocalRefused(RuntimeError):
    """An agent other than oracle/noop would run on the local backend without
    the explicit opt-in. str() is one line that says why and how to opt in."""


def check_local_agents(agent_names: list[str], backend: str, allowed: bool) -> list[str]:
    """Gate for the local backend, which runs agents as the invoking user with
    no confinement: they can read anything you can, including .hindfix/tasks
    (the real fixes). Returns the non-builtin agents that will run unsandboxed
    (empty on docker, or when only oracle/noop run). Raises UnsafeLocalRefused
    unless `allowed` ([sandbox] allow_unsafe_local or --unsafe-local)."""
    if backend not in ("local", ""):
        return []
    unsafe = list(dict.fromkeys(n for n in agent_names if n not in BUILTIN))
    if unsafe and not allowed:
        raise UnsafeLocalRefused(
            f"refusing to run {', '.join(unsafe)} on the local backend: there it runs unsandboxed as you, "
            "with your files, network and .hindfix/tasks (the real fixes) in reach. Use the docker backend "
            "(the default), or opt in with --unsafe-local or [sandbox] allow_unsafe_local = true.")
    return unsafe


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def run_agents(
    agent_names: list[str],
    limit: int = 10,
    config: Config | None = None,
    sb: Sandbox | None = None,
    task_ids: list[str] | None = None,
    hints: bool = False,
    unsafe_local: bool = False,
) -> Path:
    """Run each agent on up to `limit` valid tasks (newest first). Results are
    appended to results.jsonl as they finish, so a stopped run keeps its progress.
    On the local backend, agents other than oracle/noop need `unsafe_local` or
    [sandbox] allow_unsafe_local (see check_local_agents)."""
    config = config or models.load_config()
    agents = [get_agent(n, config) for n in agent_names]  # fail fast on unknown names
    for a in agents:
        a.home_files()  # fail fast on a missing or unreadable home_files entry (raises ValueError)
    if hints and config.repo.profile.name != "python":
        # hints read Python source (ast) and pytest test ids; elsewhere they would be empty or wrong
        raise ValueError(f"--hints supports Python repos only, not {config.repo.profile.name}")
    backend = sb.name if sb is not None else config.sandbox.backend
    unsafe = check_local_agents([a.name for a in agents], backend,
                                unsafe_local or config.sandbox.allow_unsafe_local)
    sb = sb or default_sandbox(config)
    if unsafe:
        print(f"hindfix: WARNING: {', '.join(unsafe)} will run on the local backend, NOT sandboxed: as you, "
              "with full access to your files and network, including .hindfix/tasks (the real fixes).",
              file=sys.stderr, flush=True)
    repo = Path(models.RepoMeta.load().path)
    valid = models.load_tasks(models.STATUS_VALID)
    if task_ids:
        unknown = set(task_ids) - {t.task_id for t in valid}
        if unknown:
            raise ValueError(f"not valid tasks: {', '.join(sorted(unknown))}")
        tasks = [t for t in valid if t.task_id in set(task_ids)]
    else:
        tasks = valid[:limit]
    if not tasks:
        raise RuntimeError("no valid tasks: run `hindfix validate` first")
    run_id = new_run_id()
    run_dir = models.runs_dir() / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "results.jsonl").open("a") as fh:
        for task in tasks:
            for agent in agents:
                r = run_one(sb, repo, task, agent, config.repo, run_id, run_dir, hints)
                fh.write(r.to_json() + "\n")
                fh.flush()
                status = "TIMEOUT" if r.timed_out else ("PASS" if r.resolved else "FAIL")
                extra = f" ({r.error})" if r.error else ""
                print(f"  {task.task_id} {r.agent}: {status} f2p {r.f2p_passed}/{r.f2p_total} "
                      f"p2p {r.p2p_passed}/{r.p2p_total} {r.duration_s:.0f}s{extra}", flush=True)
    return run_dir
