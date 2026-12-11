"""Stage 2: keep only tasks where the tests prove the bug existed.

For each candidate:
  B = tree at the fix commit; A = tree at the base commit with the task's test
  files replaced by their fix-commit versions. Each side: fresh workspace,
  install, run the task's test files twice, read JUnit outcomes.
  Tests whose outcome differs between the two runs of a side are dropped.
  fail_to_pass = stable-pass in B and not passing in A (missing counts as not
  passing). pass_to_pass = stable-pass in both. Valid iff fail_to_pass.

B runs first so a fix commit that does not install or has no passing tests is
rejected without paying for A.
"""
from __future__ import annotations

import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import models
from .models import (
    REJECT_FLAKY,
    REJECT_HARNESS_ERROR,
    REJECT_INSTALL_FAILED,
    REJECT_NO_FAILING_TEST,
    REJECT_TIMEOUT,
    STATUS_REJECTED,
    STATUS_VALID,
    Config,
    RepoConfig,
    Task,
)
from .sandbox import (RunResult, Sandbox, Workspace, default_sandbox, export_tree, init_single_commit,
                      overlay_files, read_untrusted)

PASSED = "passed"


# ---------------------------------------------------------------- junit


def parse_junit(path: Path) -> dict[str, str]:
    """Map test id (`classname::name`) -> passed | failed | error | skipped.
    A missing or unparseable file yields {} (every test counts as not passing)."""
    # the file is written by the test process, i.e. possibly by code under test
    data = read_untrusted(path)
    if data is None:
        return {}
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return {}
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        outcome = PASSED
        for child in case:
            if child.tag in ("failure", "error", "skipped"):
                outcome = {"failure": "failed"}.get(child.tag, child.tag)
                break
        # a test id seen twice (e.g. error in teardown) keeps its worst outcome
        if outcomes.get(test_id, PASSED) == PASSED:
            outcomes[test_id] = outcome
    return outcomes


def build_test_command(template: str, junit: Path, files: list[str]) -> str:
    return template.format(junit=shlex.quote(str(junit)), files=" ".join(shlex.quote(f) for f in files))


# ---------------------------------------------------------------- one side


class SideFailed(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


@dataclass
class SideOutcome:
    runs: list[dict[str, str]] = field(default_factory=list)

    @property
    def flaky(self) -> set[str]:
        ids = set().union(*self.runs) if self.runs else set()
        return {t for t in ids if len({r.get(t, "missing") for r in self.runs}) > 1}

    @property
    def stable_passed(self) -> set[str]:
        if not self.runs:
            return set()
        return {t for t in self.runs[0] if all(r.get(t) == PASSED for r in self.runs)}


def install(sb: Sandbox, ws: Workspace, cfg: RepoConfig, log: "Log") -> dict[str, str]:
    """Create the venv and run the install command. Returns the env to reuse.
    Raises SideFailed(install_failed | timeout)."""
    sb.set_phase(ws, "install")  # docker allowlist: the package registries only
    if cfg.profile.env_setup == "venv":
        r = sb.create_venv(ws, cfg.python)
        log.add("venv", r)
        _check_limit(r, "venv creation")
        if r.timed_out:
            raise SideFailed(REJECT_TIMEOUT, "venv creation timed out")
        if r.exit_code != 0:
            raise SideFailed(REJECT_INSTALL_FAILED, "venv creation failed")
    env = sb.env(ws)
    r = sb.run(cfg.install, ws.workspace, env, timeout=cfg.install_timeout_s)
    log.add("install", r)
    _check_limit(r, "install")
    if r.timed_out:
        raise SideFailed(REJECT_TIMEOUT, "install timed out")
    if r.exit_code != 0:
        raise SideFailed(REJECT_INSTALL_FAILED, f"install exited {r.exit_code}")
    return env


def run_tests(
    sb: Sandbox, ws: Workspace, env: dict[str, str], cfg: RepoConfig, files: list[str], log: "Log", label: str
) -> dict[str, str]:
    sb.set_phase(ws, "tests")  # docker allowlist: no network at all
    junit = ws.task_dir / f"junit-{label}.xml"
    junit.unlink(missing_ok=True)
    r = sb.run(build_test_command(cfg.test, junit, files), ws.workspace, env, timeout=cfg.test_timeout_s)
    log.add(label, r)
    _check_limit(r, label)
    if r.timed_out:
        raise SideFailed(REJECT_TIMEOUT, f"{label} timed out")
    return parse_junit(junit)


def _check_limit(r: RunResult, what: str) -> None:
    """A command the sandbox stopped for a resource limit fails the side with
    that limit as the reason (e.g. disk_limit), not as a generic failure."""
    if r.limit:
        raise SideFailed(r.limit, f"{what} stopped: the workspace reached the sandbox disk limit")


def run_side(sb: Sandbox, repo: Path, task: Task, side: str, cfg: RepoConfig, files: list[str], log: "Log") -> SideOutcome:
    out = SideOutcome()
    # Same shape as evaluation: tree + one-commit .git, install, then (side A)
    # the fix-commit test files, so validate and evaluate see the same thing.
    with sb.workspace(trusted=True) as ws:  # only the repo's own commits run here
        export_tree(repo, task.fix_commit if side == "B" else task.base_commit, ws.workspace)
        init_single_commit(ws.workspace)
        env = install(sb, ws, cfg, log.child(side))
        if side == "A":
            overlay_files(repo, task.fix_commit, task.test_files, ws.workspace)
        for i in range(2):
            out.runs.append(run_tests(sb, ws, env, cfg, files, log.child(side), f"test{i + 1}"))
    return out


# ---------------------------------------------------------------- logging


class Log:
    """Writes each subprocess's output to .hindfix/validation/<task>/<side>_<step>.log."""

    def __init__(self, directory: Path, prefix: str = ""):
        self.directory = directory
        self.prefix = prefix

    def child(self, prefix: str) -> "Log":
        return Log(self.directory, prefix)

    def add(self, step: str, r: RunResult) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        name = f"{self.prefix}_{step}.log" if self.prefix else f"{step}.log"
        (self.directory / name).write_text(
            f"$ {r.cmd}\n# exit={r.exit_code} timed_out={r.timed_out} duration={r.duration_s:.1f}s\n"
            f"\n--- stdout\n{r.stdout}\n--- stderr\n{r.stderr}\n"
        )


# ---------------------------------------------------------------- task


def validate_task(task: Task, repo: Path, cfg: RepoConfig, sb: Sandbox | None = None) -> Task:
    """Fill in fail_to_pass / pass_to_pass and set status. Saves the task."""
    sb = sb or default_sandbox()
    log = Log(models.validation_logs_dir() / task.task_id)
    files = [
        f for f in task.test_files
        if cfg.profile.is_runnable_test_file(f) and _exists_at(repo, task.fix_commit, f)
    ]
    task.fail_to_pass, task.pass_to_pass = [], []
    task.test_strength = None  # measured against fail_to_pass, which is recomputed here
    try:
        if not files:
            raise SideFailed(REJECT_NO_FAILING_TEST, "no runnable test files at the fix commit")
        b = run_side(sb, repo, task, "B", cfg, files, log)
        if not b.stable_passed:
            raise SideFailed(REJECT_FLAKY if b.flaky else REJECT_NO_FAILING_TEST, "nothing passes at the fix commit")
        a = run_side(sb, repo, task, "A", cfg, files, log)
        flaky = a.flaky | b.flaky
        a_passed = a.stable_passed
        f2p = sorted(t for t in b.stable_passed - flaky if t not in a_passed)
        p2p = sorted(t for t in b.stable_passed & a_passed if t not in flaky)
        task.fail_to_pass, task.pass_to_pass = f2p, p2p
        if not f2p:
            # a test that fails in A but is flaky somewhere would have counted
            flaky_candidates = {t for t in flaky if t not in a_passed}
            raise SideFailed(REJECT_FLAKY if flaky_candidates else REJECT_NO_FAILING_TEST)
        task.status, task.reject_reason = STATUS_VALID, None
    except SideFailed as e:
        task.status, task.reject_reason = STATUS_REJECTED, e.reason
        if e.detail:
            log.directory.mkdir(parents=True, exist_ok=True)
            (log.directory / "reason.txt").write_text(f"{e.reason}: {e.detail}\n")
    except Exception as e:  # noqa: BLE001 - one odd commit must not stop validation
        task.status, task.reject_reason = STATUS_REJECTED, REJECT_HARNESS_ERROR
        task.fail_to_pass, task.pass_to_pass = [], []
        log.directory.mkdir(parents=True, exist_ok=True)
        (log.directory / "reason.txt").write_text(f"{REJECT_HARNESS_ERROR}: {type(e).__name__}: {e}\n")
    task.save()
    return task


def _exists_at(repo: Path, commit: str, path: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-e", f"{commit}:{path}"], capture_output=True, timeout=60
    ).returncode == 0


def warn_if_local(sb: Sandbox) -> None:
    """validate and strength run the repo's own install and test code; on the
    local backend that happens on this machine, as you."""
    if sb.name == "local":
        print("hindfix: warning: local backend: the repo's install and test code runs on this machine, as you, "
              "unsandboxed (use the docker backend to contain it).", file=sys.stderr, flush=True)


def validate_tasks(limit: int | None = None, config: Config | None = None, sb: Sandbox | None = None) -> list[Task]:
    """Validate candidates newest first. With `limit`, stop once that many
    tasks are valid (tasks already valid from an earlier run count)."""
    cfg = config or models.load_config()
    meta = models.RepoMeta.load()
    repo = Path(meta.path)
    sb = sb or default_sandbox(cfg)
    warn_if_local(sb)
    already_valid = len(models.load_tasks(STATUS_VALID))
    done: list[Task] = []
    for task in models.load_tasks(models.STATUS_CANDIDATE):
        if limit is not None and already_valid >= limit:
            break
        validate_task(task, repo, cfg.repo, sb)
        done.append(task)
        print(f"  {task.task_id}: {task.status}{' (' + task.reject_reason + ')' if task.reject_reason else ''}", flush=True)
        if task.status == STATUS_VALID:
            already_valid += 1
    return done
