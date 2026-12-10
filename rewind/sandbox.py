"""Isolation for install, test and agent subprocesses.

All other stages go through this module only. Today there is one backend,
LocalSandbox (temp directories + per-workspace venvs). A DockerSandbox can be
added later behind the same interface without touching the other stages.

Workspace layout (one temp root per workspace, deleted when done):

    <root>/workspace   the repo tree (cwd for install, tests and the agent)
    <root>/venv        the workspace's virtualenv (outside the tree, so it is
                       never part of a model patch)
    <root>/task        prompt.txt, junit xml files, scratch
    <root>/home        throwaway HOME

At most one workspace exists on disk at a time (callers use the context
manager and finish one before opening the next). All workspaces share one pip
cache directory.
"""
from __future__ import annotations

import abc
import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence


@dataclass
class RunResult:
    cmd: str
    exit_code: int | None  # None when killed by timeout
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool


@dataclass
class Workspace:
    root: Path
    workspace: Path
    venv: Path
    task_dir: Path
    home: Path

    @property
    def prompt_file(self) -> Path:
        return self.task_dir / "prompt.txt"


class Sandbox(abc.ABC):
    """The one isolation interface. Every subprocess goes through `run`."""

    @abc.abstractmethod
    def run(
        self,
        cmd: str,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: float = 600,
    ) -> RunResult:
        """Run shell command `cmd` (via /bin/sh -c) with cwd and EXACTLY the
        env given (no inheritance from os.environ). On timeout, kill the whole
        process group, set timed_out=True and exit_code=None. Never raises for
        non-zero exit or timeout."""

    @abc.abstractmethod
    def workspace(self) -> contextlib.AbstractContextManager[Workspace]:
        """Context manager: create a fresh workspace root (layout above) and
        delete it entirely on exit, even on error."""

    @abc.abstractmethod
    def create_venv(self, ws: Workspace, python: str) -> RunResult:
        """Create ws.venv with interpreter python<version> (e.g. "3.12" ->
        python3.12 on PATH). Fall back to the version string as a command
        name if it is not a bare version."""

    @abc.abstractmethod
    def env(
        self,
        ws: Workspace,
        passthrough: Sequence[str] = (),
        home: str = "temp",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Build the env for a subprocess in `ws`:
        - PATH = ws.venv/bin first, then a minimal system PATH
          (/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin) plus
          the directory of the `git` and `claude` executables if found
        - VIRTUAL_ENV = ws.venv
        - HOME = ws.home when home == "temp", the real HOME when "host"
        - PIP_CACHE_DIR = the shared pip cache
        - PIP_DISABLE_PIP_VERSION_CHECK=1, PYTHONDONTWRITEBYTECODE=1,
          LANG/LC_ALL=C.UTF-8 if not given
        - REWIND_WORKSPACE = ws.workspace, REWIND_PROMPT_FILE = ws.prompt_file
        - each name in `passthrough` copied from os.environ if set
        - `extra` applied last
        Nothing else from os.environ."""


# ---------------------------------------------------------------- git tree helpers
# Host-side helpers that materialise trees into a workspace. They do not need
# isolation (they only read the source repo), but they live here so a Docker
# backend can reuse them when building mounts.


def export_tree(repo: Path, commit: str, dest: Path) -> None:
    """Write the tree of `commit` into `dest` with `git archive | tar -x`.
    No .git, no history."""
    raise NotImplementedError


def overlay_files(repo: Path, commit: str, paths: Sequence[str], dest: Path) -> None:
    """For each path: write its content at `commit` into dest/path (creating
    parent dirs). If the path does not exist at `commit`, delete dest/path if
    present."""
    raise NotImplementedError


def init_single_commit(dest: Path) -> None:
    """`git init` in dest, write .git/info/exclude (__pycache__/, *.pyc,
    *.egg-info/, .pytest_cache/, build/, dist/), add everything and make
    exactly one commit with a fixed neutral identity ("rewind
    <rewind@localhost>") and message "base". No remotes, no tags."""
    raise NotImplementedError


def default_sandbox() -> Sandbox:
    """The backend selected for this run. Today always LocalSandbox."""
    return LocalSandbox()


class LocalSandbox(Sandbox):
    """No-container backend: temp dirs, per-workspace venv, scrubbed env, temp
    HOME, process-group kill on timeout. Shared pip cache at
    ~/.cache/rewind/pip (override with REWIND_PIP_CACHE)."""

    # implementation pending
