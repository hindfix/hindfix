"""Isolation for install, test and agent subprocesses.

All other stages go through this module only. Two backends share one
interface: DockerSandbox (the default: a container per workspace) and
LocalSandbox (temp directories + per-workspace venvs on this machine, no
confinement).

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
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Sequence

from .models import REJECT_DISK_LIMIT

# Minimal system PATH for sandboxed subprocesses (see Sandbox.env).
SYSTEM_PATH = ("/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")

# Each captured stream keeps only its last OUTPUT_CAP bytes, so a runaway agent
# printing forever cannot exhaust host memory. A marker is prepended when
# output was dropped.
OUTPUT_CAP = 2 * 1024 * 1024

# Grace period between SIGTERM and SIGKILL of a timed-out process group.
KILL_GRACE_S = 3.0


@dataclass
class RunResult:
    cmd: str
    exit_code: int | None  # None when killed by timeout
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool
    # Set when the sandbox stopped the command for a resource limit, e.g.
    # "disk_limit" (models.REJECT_DISK_LIMIT): the workspace reached its disk cap.
    limit: str | None = None


@dataclass
class Workspace:
    root: Path
    workspace: Path
    venv: Path
    task_dir: Path
    home: Path
    # Random per-workspace token, exported to every process as HINDFIX_WS_TOKEN
    # so processes that escaped their group can still be found and reaped.
    token: str = ""
    # The workspace path as the agent sees it (a container path under Docker).
    agent_workspace: str = ""
    # env name -> placeholder, while the proxy injects the real value (agent phase)
    placeholders: dict[str, str] = field(default_factory=dict)

    @property
    def prompt_file(self) -> Path:
        return self.task_dir / "prompt.txt"

    @property
    def agent_path(self) -> str:
        return self.agent_workspace or str(self.workspace)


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

    # True when agent `setup` commands are baked into the workspace image, so
    # agents must not run them again at act time.
    bakes_setup: bool = False
    name: str = "local"
    runtime: str = "default"  # [sandbox] runtime; recorded in each Result
    # True when the backend can keep credentials out of the agent (set_phase inject)
    injects: bool = False

    def reap(self, ws: Workspace) -> list[int]:
        """Kill every process still running for `ws` (after the agent phase)."""
        return reap_workspace(ws)

    def set_phase(self, ws: Workspace, phase: str, hosts: Sequence[str] | None = None,
                  registries: bool = False, inject: Inject | None = None) -> None:
        """Tell the sandbox what runs next in `ws` (one of PHASES), so it can
        give it only the network that needs (see phase_hosts). `hosts`,
        `registries` and `inject` apply to the agent phase only; with `inject`
        (backends with `injects` only) the agent gets placeholders for those
        env names (ws.placeholders, used by env()) and the proxy the real
        values. Call it between commands, never while one runs. The local
        backend has no network control."""
        _check_phase(phase)
        ws.placeholders = {}

    @abc.abstractmethod
    def workspace(self, image_setup: Sequence[str] = (), trusted: bool = False,
                  intercept: Sequence[str] = ()) -> contextlib.AbstractContextManager[Workspace]:
        """Context manager: create a fresh workspace root (layout above) and
        delete it entirely on exit, even on error. `trusted` workspaces run only
        the repo's own commits (validation), never agent code; backends may
        share state such as the pip cache with them only. `intercept`: hosts
        the agent phase may inject credentials for (backends with `injects`
        make the workspace's CA for them)."""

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
        - HINDFIX_WORKSPACE = ws.workspace, HINDFIX_PROMPT_FILE = ws.prompt_file
        - each name in `passthrough` copied from os.environ if set; a name
          the proxy injects (ws.placeholders) gets its placeholder instead
        - `extra` applied last
        Nothing else from os.environ."""


@dataclass
class Inject:
    """Credential injection for an agent: the env `names` whose real values
    the proxy holds, the `hosts` it intercepts for them, and the `endpoints`
    ("POST /v1/messages") allowed there."""

    names: list[str]
    hosts: list[str]
    endpoints: list[str]


def placeholder_for(real: str) -> str:
    """A random stand-in for a credential. It keeps a recognisable key prefix
    (e.g. "sk-ant-oat01-") so CLIs that tell key types apart by prefix still
    do; nothing else of the real value."""
    m = re.match(r"(sk-ant-[a-z]+\d*-)", real)
    return (m.group(1) if m else "") + "hindfix-placeholder-" + secrets.token_hex(24)


def _passthrough(ws: Workspace, names: Sequence[str]) -> dict[str, str]:
    out = {}
    for name in names:
        if name in ws.placeholders:
            out[name] = ws.placeholders[name]
        elif name in os.environ:
            out[name] = os.environ[name]
    return out


# ---------------------------------------------------------------- network phases
#
# What runs in a workspace, in order: install (venv + install command), then
# in an agent workspace the agent, or in a test workspace the tests. On the
# docker backend with network = "allowlist" each phase gets its own hosts.

PHASES = ("install", "agent", "tests")


def _check_phase(phase: str) -> None:
    if phase not in PHASES:
        raise ValueError(f"unknown sandbox phase {phase!r}; known: {', '.join(PHASES)}")


def phase_hosts(phase: str, install_hosts: Sequence[str], agent_hosts: Sequence[str],
                agent_override: Sequence[str] | None = None, registries: bool = False) -> list[str]:
    """The hosts a phase may reach through the allowlist proxy:
    - install: install_hosts (the package registries)
    - agent: the agent's own allow_hosts, else agent_hosts (the model API);
      plus install_hosts when the agent opted in with `registries`
    - tests: nothing"""
    _check_phase(phase)
    if phase == "install":
        hosts = list(install_hosts)
    elif phase == "agent":
        hosts = list(agent_hosts if agent_override is None else agent_override)
        if registries:
            hosts += install_hosts
    else:
        hosts = []
    return list(dict.fromkeys(hosts))


# ---------------------------------------------------------------- git tree helpers
# Host-side helpers that materialise trees into a workspace. They do not need
# isolation (they only read the source repo), but they live here so a Docker
# backend can reuse them when building mounts.


def export_tree(repo: Path, commit: str, dest: Path) -> None:
    """Write the tree of `commit` into `dest` with `git archive | tar -x`.
    No .git, no history."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "-C", str(repo), "archive", "--format=tar", commit],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        tar = subprocess.run(
            ["tar", "-x", "-f", "-", "-C", str(dest)],
            stdin=archive.stdout,
            capture_output=True,
            timeout=600,
        )
    except subprocess.TimeoutExpired:
        archive.kill()
        raise RuntimeError(f"export_tree {commit}: tar timed out") from None
    finally:
        assert archive.stdout is not None
        archive.stdout.close()
    try:
        _, archive_err = archive.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        archive.kill()
        archive.communicate()
        raise RuntimeError(f"export_tree {commit}: git archive timed out") from None
    if archive.returncode != 0:
        raise RuntimeError(
            f"git archive {commit} failed: {archive_err.decode(errors='replace').strip()}"
        )
    if tar.returncode != 0:
        raise RuntimeError(f"tar -x failed: {tar.stderr.decode(errors='replace').strip()}")


def _git_bytes(repo: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(repo), *args],
        capture_output=True,
        timeout=timeout,
    )


def _safe_target(dest: Path, rel: str) -> Path:
    """dest/rel, refusing anything that would land outside dest (absolute
    paths, `..`, or a parent directory that is a symlink pointing out)."""
    if not rel or os.path.isabs(rel) or ".." in Path(rel).parts:
        raise ValueError(f"refusing unsafe path {rel!r}")
    root = dest.resolve()
    target = dest / rel
    parent = target.parent.resolve()
    if parent != root and not parent.is_relative_to(root):
        raise ValueError(f"path {rel!r} escapes {dest}")
    return parent / target.name


def _remove_path(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        _force_rmtree(p)


def overlay_files(repo: Path, commit: str, paths: Sequence[str], dest: Path) -> None:
    """For each path: write its content at `commit` into dest/path (creating
    parent dirs). If the path does not exist at `commit`, delete dest/path if
    present."""
    # Implementation note: `git ls-tree` is used instead of `cat-file -e` so we
    # get existence, mode (exec bit, symlink) and blob id in one call; the blob
    # is read as bytes so binary files survive.
    dest = Path(dest)
    for rel in paths:
        target = _safe_target(dest, rel)
        ls = _git_bytes(repo, "ls-tree", "-z", "--full-tree", commit, "--", rel)
        if ls.returncode != 0:
            raise RuntimeError(
                f"git ls-tree {commit} {rel} failed: {ls.stderr.decode(errors='replace').strip()}"
            )
        entry = ls.stdout.split(b"\0", 1)[0]
        if not entry:
            if target.exists() or target.is_symlink():
                _remove_path(target)
            continue
        meta, _, _name = entry.partition(b"\t")
        mode, otype, sha = meta.decode().split()
        if otype != "blob":
            raise ValueError(f"{rel!r} at {commit} is a {otype}, not a file")
        blob = _git_bytes(repo, "cat-file", "blob", sha)
        if blob.returncode != 0:
            raise RuntimeError(
                f"git cat-file {sha} failed: {blob.stderr.decode(errors='replace').strip()}"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            _remove_path(target)
        if mode == "120000":
            os.symlink(blob.stdout, target)
        else:
            write_fresh(target, blob.stdout)
            if mode == "100755":
                target.chmod(target.stat().st_mode | 0o111)


def write_files(dest: Path, files: dict[str, bytes | None]) -> None:
    """Write each file's content into dest/path (None = delete it), keeping the
    exec bit of a file that was already there. Paths must stay inside dest."""
    dest = Path(dest)
    for rel, data in files.items():
        target = _safe_target(dest, rel)
        mode = None
        if target.is_file() and not target.is_symlink():
            mode = target.stat().st_mode
        if target.exists() or target.is_symlink():
            _remove_path(target)
        if data is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        write_fresh(target, data)
        if mode is not None:
            target.chmod(stat.S_IMODE(mode))


_EXCLUDES = ("__pycache__/", "*.pyc", "*.egg-info/", ".pytest_cache/", "build/", "dist/")


def _isolated_git_env() -> dict[str, str]:
    """Env for host-side git that ignores the user's global/system config
    (hooks, templates, signing, aliases) and any inherited GIT_DIR etc."""
    return {
        "PATH": os.environ.get("PATH", ":".join(SYSTEM_PATH)),
        "HOME": os.environ.get("HOME", "/"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def init_single_commit(dest: Path) -> None:
    """`git init` in dest, write .git/info/exclude (__pycache__/, *.pyc,
    *.egg-info/, .pytest_cache/, build/, dist/), add everything and make
    exactly one commit with a fixed neutral identity ("hindfix
    <hindfix@localhost>") and message "base". No remotes, no tags."""
    dest = Path(dest)
    env = _isolated_git_env()
    base = [
        "git",
        "-c", "user.name=hindfix",
        "-c", "user.email=hindfix@localhost",
        "-c", "commit.gpgsign=false",
        "-c", "tag.gpgsign=false",
        "-c", "init.defaultBranch=main",
        "-c", "core.hooksPath=/dev/null",
        # no background gc/maintenance: it would still be writing .git (lock
        # files) while the copy below runs
        "-c", "maintenance.auto=false", "-c", "gc.auto=0",
        "-C", str(dest),
    ]

    def g(*args: str) -> None:
        proc = subprocess.run([*base, *args], env=env, capture_output=True, text=True,
                              errors="replace", timeout=300)
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} in {dest} failed: {proc.stderr.strip()}")

    # --template= : no template dir, so no sample hooks or other template files.
    g("init", "-q", "--template=")
    info = dest / ".git" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "exclude").write_text("\n".join(_EXCLUDES) + "\n")
    g("add", "-A")
    g("commit", "-q", "--no-verify", "--allow-empty", "-m", "base")
    # hindfix's own copy of the repo metadata, beside (not inside) the workspace.
    # Host-side git uses it, so nothing an agent writes into workspace/.git
    # (config with fsmonitor/filter/textconv commands, a rewritten history)
    # is ever read on the host.
    trusted = trusted_git_dir(dest)
    if trusted.exists():
        _force_rmtree(trusted)
    shutil.copytree(dest / ".git", trusted, symlinks=True, ignore=shutil.ignore_patterns("*.lock"))


def host_dir(ws: Workspace) -> Path:
    """A directory in the workspace root that is never mounted into a
    container: for files only hindfix may write (the captured patch)."""
    d = ws.root / ".host"
    d.mkdir(exist_ok=True)
    return d


def write_fresh(path: Path, data: bytes) -> None:
    """Write a new regular file at `path`, replacing whatever is there without
    following it: a symlink left at `path` is removed, never written through."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def write_home_files(home: Path, files: dict[str, bytes]) -> None:
    """Write `files` ({path relative to home: bytes}, paths checked by
    models.parse_home_files) under `home`: directories 0700, files 0600, owned
    by us (the uid every sandboxed command runs as). Code ran in the workspace
    before (install), so nothing found under `home` is trusted: every step is
    relative to a directory fd and never follows a symlink; a symlink or file
    where a directory belongs is replaced, and so is whatever is at the file's
    own path. Raises OSError (e.g. a directory where the file belongs)."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    top = os.open(home, flags)
    try:
        for rel, data in files.items():
            *dirs, name = rel.split("/")
            fd = os.dup(top)
            try:
                for part in dirs:
                    try:
                        nfd = os.open(part, flags, dir_fd=fd)
                    except FileNotFoundError:
                        os.mkdir(part, 0o700, dir_fd=fd)
                        nfd = os.open(part, flags, dir_fd=fd)
                    except OSError:  # a symlink or a file: not ours to follow
                        os.unlink(part, dir_fd=fd)
                        os.mkdir(part, 0o700, dir_fd=fd)
                        nfd = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = nfd
                    os.fchmod(fd, 0o700)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=fd)
                out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                              0o600, dir_fd=fd)
                with os.fdopen(out, "wb") as f:
                    os.fchmod(f.fileno(), 0o600)
                    f.write(data)
            finally:
                os.close(fd)
    finally:
        os.close(top)


def read_untrusted(path: Path, max_bytes: int = 64 * 1024 * 1024) -> bytes | None:
    """Read a file that code inside a workspace may have written. Only a
    regular file of at most max_bytes is read; a symlink, device, directory,
    missing or oversized file gives None."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks, left = [], max_bytes
        while left > 0 and (chunk := os.read(fd, min(left, 1 << 20))):
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def trusted_git_dir(dest: Path) -> Path:
    """Where hindfix keeps its copy of dest/.git: dest's sibling, never mounted
    into a container."""
    dest = Path(dest)
    return dest.parent / f".{dest.name}.git"


def host_git(dest: Path, *args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    """Run the host's git (absolute path, isolated config, hooks off) in dest.
    Used for steps the agent must not influence: patch capture and integrity
    checks. A `git` the agent planted on PATH (e.g. in the venv) is not used."""
    exe = shutil.which("git", path=os.environ.get("PATH", ":".join(SYSTEM_PATH))) or "/usr/bin/git"
    trusted = trusted_git_dir(dest)
    if not trusted.is_dir():
        # never fall back to dest/.git: code in the workspace can write it
        raise RuntimeError(f"no hindfix git metadata for {dest}: call init_single_commit first")
    where = ["-C", str(dest), "--git-dir", str(trusted), "--work-tree", str(dest)]
    return subprocess.run(
        [exe, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
         "-c", "maintenance.auto=false", "-c", "gc.auto=0",
         "-c", "user.name=hindfix", "-c", "user.email=hindfix@localhost", *where, *args],
        env=_isolated_git_env(), capture_output=True, timeout=timeout,
    )


def _hindfix_started_pids() -> set[int]:
    """Pids of processes started through a hindfix sandbox (they carry a
    HINDFIX_WS_TOKEN in their environment)."""
    flags = ["-axwwE"] if sys.platform == "darwin" else ["axeww"]
    pids: set[int] = set()
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        ps = subprocess.run(["ps", *flags, "-o", "pid=,command="], capture_output=True,
                            text=True, errors="replace", timeout=30)
        for line in ps.stdout.splitlines():
            if "HINDFIX_WS_TOKEN=" in line:
                with contextlib.suppress(ValueError, IndexError):
                    pids.add(int(line.split(None, 1)[0]))
    return pids


def reap_workspace(ws: Workspace, only_hindfix_started: bool = False) -> list[int]:
    """Kill every process that still belongs to `ws`: carries its token in
    its environment, or has a file or cwd under ws.root. Catches processes
    that left their process group (setsid, double fork). A process that both
    scrubbed its environment and left the directory still escapes; only a
    container or separate user closes that. Returns the pids killed."""
    pids: set[int] = set()
    if ws.token:
        flags = ["-axwwE"] if sys.platform == "darwin" else ["axeww"]
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            ps = subprocess.run(["ps", *flags, "-o", "pid=,command="], capture_output=True,
                                text=True, errors="replace", timeout=30)
            for line in ps.stdout.splitlines():
                if f"HINDFIX_WS_TOKEN={ws.token}" in line:
                    with contextlib.suppress(ValueError):
                        pids.add(int(line.split(None, 1)[0]))
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if os.path.exists(lsof):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run([lsof, "-t", "+D", str(ws.root)], capture_output=True,
                                 text=True, timeout=60)
            pids.update(int(p) for p in out.stdout.split() if p.isdigit())
    if only_hindfix_started:
        # e.g. the stale sweep: a terminal or editor the user left open in the
        # folder is not ours to kill
        pids &= _hindfix_started_pids()
    pids.discard(os.getpid())
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return sorted(pids)


OWNER_FILE = ".hindfix-owner"  # pid of the hindfix process that created the workspace


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_stale_workspaces(max_age_s: float = 3600) -> list[Path]:
    """Delete workspaces left behind by a hindfix process that was killed
    (SIGKILL, closed terminal). A workspace is stale when its owner pid is
    dead, or it has no owner file and is older than max_age_s. Workspaces of
    live hindfix processes are never touched."""
    removed = []
    roots = [*Path(tempfile.gettempdir()).glob("hindfix-ws-*"), *_docker_ws_base(create=False).glob("hindfix-ws-*")]
    for root in roots:
        owner = root / OWNER_FILE
        try:
            if owner.exists():
                stale = not _alive(int(owner.read_text().strip() or 0))
            else:
                stale = time.time() - root.stat().st_mtime > max_age_s
        except (OSError, ValueError):
            continue
        if stale:
            reap_workspace(Workspace(root, root / "workspace", root / "venv", root / "task", root / "home"),
                           only_hindfix_started=True)
            _force_rmtree(root)
            removed.append(root)
    return removed


# ---------------------------------------------------------------- disk cap
# A Docker workspace root is a bind mount from the host (shared into the VM),
# so container storage options never apply to it (--storage-opt size= also
# needs xfs with pquota; Colima's overlayfs snapshotter ignores it). Instead a
# watchdog in DockerSandbox.run adds up the root's allocated bytes while each
# command runs and stops everything in the container once it is over
# [sandbox] disk_limit. It is a soft cap: a fast writer can overshoot by what
# it writes between two checks.
#
# Tried and dropped: a size-capped APFS sparse disk image mounted at the root
# (hdiutil, no root needed). It enforces ENOSPC through Colima's virtiofs, but
# the VM keeps deleted files referenced (space comes back seconds later, the
# image can't be detached meanwhile), and a fresh image's mount intermittently
# failed with "not a directory" (inode numbers reused across images).


def tree_usage(root: Path, stop_after: int | None = None) -> int:
    """Bytes allocated under `root` (st_blocks, so sparse files count only what
    they really use; hard links counted once; symlinks not followed). Stops
    early once over `stop_after`. A folder made unreadable (e.g. chmod 000 to
    hide what's in it) is opened for the count and its mode put back after."""
    total = 0
    seen: set[tuple[int, int]] = set()
    restore: list[tuple[str, int]] = []
    stack = [str(root)]
    try:
        while stack:
            d = stack.pop()
            try:
                it = os.scandir(d)
            except PermissionError:
                try:
                    mode = os.lstat(d).st_mode
                    os.chmod(d, mode | stat.S_IRUSR | stat.S_IXUSR)
                    restore.append((d, stat.S_IMODE(mode)))
                    it = os.scandir(d)
                except OSError:
                    continue
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_nlink > 1 and not stat.S_ISDIR(st.st_mode):
                        if (st.st_dev, st.st_ino) in seen:
                            continue
                        seen.add((st.st_dev, st.st_ino))
                    total += st.st_blocks * 512
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(e.path)
            if stop_after is not None and total > stop_after:
                break
    finally:
        for d, mode in reversed(restore):
            with contextlib.suppress(OSError):
                os.chmod(d, mode)
    return total


def _human(n: int) -> str:
    for unit, size in (("g", 1 << 30), ("m", 1 << 20), ("k", 1 << 10)):
        if n >= size:
            return f"{n / size:.1f}".removesuffix(".0") + unit
    return f"{n}b"


def _docker_ws_base(create: bool = True) -> Path:
    """Docker workspace roots live under the home directory: Colima and Docker
    Desktop share only that with the VM (not /tmp or /var/folders)."""
    base = Path(os.environ.get("HINDFIX_DOCKER_WS") or Path.home() / ".cache" / "hindfix" / "ws")
    if create:
        base.mkdir(parents=True, exist_ok=True)
    return base


# Where each piece of a workspace root is mounted inside the container.
CONTAINER_PATHS = {
    "workspace": "/workspace",
    "task": "/task",
    "venv": "/venv",
    "home": "/home/hindfix",
    "tmp": "/tmp",
}
CONTAINER_PIP_CACHE = "/pip-cache"
CONTAINER_PATH = ("/venv/bin", "/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")


class DockerSandbox(Sandbox):
    """Container backend. Files are still prepared on the host (git archive,
    overlays, patch capture); every command runs inside one container per
    workspace, as the host uid, with only the workspace pieces and the pip
    cache mounted. The agent sees /workspace, /task/prompt.txt, /venv and
    HOME=/home/hindfix: nothing of the host, .hindfix/ included.

    Agent `setup` commands are baked into the image (bakes_setup), so they
    run once per setup list, as root, at build time."""

    bakes_setup = True
    name = "docker"

    # run() wakes every DISK_POLL_S; the disk walk runs at most every
    # DISK_WALK_MIN_S, and further apart when a big tree makes it slow.
    DISK_POLL_S = 0.5
    DISK_WALK_MIN_S = 1.0

    def __init__(self, python: str = "3.12", network: str = "allowlist", memory: str | None = "3g",
                 cpus: float | None = 2.0, pids_limit: int | None = 2048, node: str | None = None,
                 allow_hosts: Sequence[str] | None = None, disk_limit: str | int | None = "8g",
                 install_hosts: Sequence[str] | None = None, agent_hosts: Sequence[str] | None = None,
                 runtime: str = "default") -> None:
        self.docker = shutil.which("docker")
        if not self.docker:
            raise DockerUnavailable("the docker CLI is not on PATH")
        if network not in ("allowlist", "bridge", "none"):
            raise ValueError(f"unknown [sandbox] network {network!r}: use allowlist, bridge or none")
        from .models import RUNTIMES

        if runtime not in RUNTIMES:
            raise ValueError(f"unknown [sandbox] runtime {runtime!r}: use {' or '.join(RUNTIMES)}")
        self.runtime = runtime
        # every `docker run` of the sandbox (agent, proxy, helpers) gets these
        self._rt = ["--runtime", RUNTIMES[runtime]] if RUNTIMES[runtime] else []
        # Who commands run as inside the container. Normally your uid, so files
        # in the bind-mounted workspace stay yours. Under gVisor, root: Colima's
        # virtiofs shows each file as owned by whoever looks, and gVisor's file
        # proxy looks as root, so only root can write the mounts. That root is
        # root of gVisor's user-space kernel, not the VM's, still with no
        # capabilities; files still land on the host owned by you.
        self._exec_user = "0:0" if RUNTIMES[runtime] == "runsc" else f"{os.getuid()}:{os.getgid()}"
        self._keepalive: int | None = None  # pid of the open container's keepalive
        self._check_daemon()
        self._check_runtime()
        # The daemon may remap container uids (userns-remap, README "Hardening the
        # Docker VM"). gVisor containers opt out: gVisor's file proxy would then
        # run as an unmapped uid and lose write access to long-lived mounts such
        # as the shared pip cache, and gVisor already keeps the VM's kernel (and
        # its root) out of reach. Docker's default runtime keeps the remapping.
        self.userns_remap = self._daemon_remaps_users()
        if self._rt and self.userns_remap:
            self._rt = [*self._rt, "--userns=host"]
        self.python, self.network = python, network
        # network = "allowlist": the container gets no route out but an HTTPS proxy
        # that lets through the current phase's hosts only (see netproxy.py,
        # phase_hosts). Same defaults and legacy allow_hosts mapping as [sandbox].
        from .models import SandboxConfig

        hosts = SandboxConfig(allow_hosts=None if allow_hosts is None else list(allow_hosts),
                              install_hosts=None if install_hosts is None else list(install_hosts),
                              agent_hosts=None if agent_hosts is None else list(agent_hosts))
        self.install_hosts, self.agent_hosts = hosts.install_hosts, hosts.agent_hosts
        self._proxy: str | None = None
        self._net: str | None = None
        self._gen = 0  # the proxy's phase generation; see set_phase
        self._proxy_code = ""
        self.phase: str | None = None  # None until the first set_phase: nothing allowed
        self._offline = False  # the container is disconnected from its network (tests phase)
        self._intercept: list[str] = []  # hosts the open workspace's CA covers (credential injection)
        self.injects = network == "allowlist"
        self.node = node  # set for JavaScript repos: the image is node:<node>-slim based
        self.memory, self.cpus, self.pids_limit = memory, cpus, pids_limit
        from .models import parse_size

        # bytes (None = no cap): the most one workspace root may hold, checked by run()
        self.disk_limit = (disk_limit if isinstance(disk_limit, int) and not isinstance(disk_limit, bool)
                           else parse_size(disk_limit, "disk_limit"))
        self._root: Path | None = None  # root of the open workspace
        self._next_walk = 0.0
        self._active = False
        self._container: str | None = None
        self._maps: list[tuple[str, str]] = []  # (host prefix, container prefix), longest first
        self._paused = False  # set when processes could not be signalled; see _signal_all
        self._sweep_containers()
        sweep_stale_workspaces()

    def _check_daemon(self) -> None:
        """Raise DockerUnavailable unless the Docker daemon answers."""
        try:
            r = self._docker("version", "--format", "{{.Server.Version}}", timeout=30, check=False)
        except subprocess.TimeoutExpired:
            raise DockerUnavailable("the Docker daemon did not answer within 30s") from None
        except OSError as e:
            raise DockerUnavailable(f"the docker CLI could not run ({e})") from None
        if r.returncode != 0 or not r.stdout.strip():
            why = next((ln.strip() for ln in r.stderr.splitlines() if ln.strip()), "")
            raise DockerUnavailable("can't reach the Docker daemon" + (f" ({why[:200]})" if why else ""))

    def _daemon_remaps_users(self) -> bool:
        r = self._docker("info", "--format", "{{json .SecurityOptions}}", timeout=30, check=False)
        try:
            opts = json.loads(r.stdout or "[]") or []
        except ValueError:
            return False
        return any("name=userns" in str(o) for o in opts)

    def _check_runtime(self) -> None:
        """Raise DockerUnavailable if [sandbox] runtime names one the daemon lacks."""
        if not self._rt:
            return
        name = self._rt[1]
        r = self._docker("info", "--format", "{{json .Runtimes}}", timeout=30, check=False)
        try:
            known = set(json.loads(r.stdout or "{}"))
        except ValueError:
            known = set()
        if name not in known:
            raise DockerUnavailable(
                f"[sandbox] runtime = {self.runtime!r} needs the {name!r} runtime in the Docker daemon, "
                f"which has {', '.join(sorted(known)) or 'none listed'}",
                fix="Install it in the Docker VM (README, \"Hardening the Docker VM\") or set "
                    "runtime = \"default\"")

    def _sweep_containers(self) -> None:
        """Remove containers whose hindfix process died without cleaning up."""
        r = self._docker("ps", "-a", "--filter", "label=hindfix.owner",
                         "--format", '{{.ID}}\t{{.Label "hindfix.owner"}}\t{{.Label "hindfix.host"}}',
                         timeout=30, check=False)
        here = socket.gethostname()
        for line in r.stdout.splitlines():
            cid, owner, host = (line.split("\t") + ["", ""])[:3]
            # the owner pid only means something on the machine that created the
            # container (a Docker daemon can be shared)
            if host.strip() != here:
                continue
            if owner.strip().isdigit() and not _alive(int(owner)):
                self._docker("rm", "-f", cid, timeout=60, check=False)
        # then their allowlist networks (a network can't go while a container uses it)
        r = self._docker("network", "ls", "--filter", "label=hindfix.owner",
                         "--format", '{{.ID}}\t{{.Label "hindfix.owner"}}\t{{.Label "hindfix.host"}}',
                         timeout=30, check=False)
        for line in r.stdout.splitlines():
            nid, owner, host = (line.split("\t") + ["", ""])[:3]
            if host.strip() == here and owner.strip().isdigit() and not _alive(int(owner)):
                self._docker("network", "rm", nid, timeout=60, check=False)

    def _start_proxy(self, token: str, labels: list[str]) -> str:
        """network = "allowlist": an internal network plus a proxy container on it
        and on the default bridge. Returns the proxy URL for the agent container."""
        from .images import base_image

        image = base_image(self.python)  # the proxy only needs python3
        self._net = f"hindfix-net-{token[:12]}"
        self._docker("network", "create", "--internal", *labels, self._net, timeout=60)
        name = f"hindfix-proxy-{token[:12]}"
        code = (Path(__file__).parent / "netproxy.py").read_text()
        # it starts with nothing allowed; set_phase opens what each phase needs.
        # /keys: the workspace CA's key and leaf keys (credential injection), in
        # RAM, readable by the proxy's user only; gone with the container
        # The proxy is hindfix's own code and always runs on Docker's default
        # runtime: gVisor doesn't see a network connected after start, and the
        # proxy is joined to the workspace's internal network that way.
        self._docker("run", "-d", "--rm", "--name", name, *labels, "--network", "bridge",
                     "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                     "--read-only", "--memory", "256m", "--pids-limit", "256",
                     "--tmpfs", "/keys:size=1m,mode=0700,uid=65534,gid=65534",
                     "--entrypoint", "python3", image, "-c", code, timeout=120)
        self._proxy, self._proxy_code, self._gen = name, code, 0
        self._docker("network", "connect", self._net, name, timeout=60)
        ip = self._docker("inspect", "-f", '{{(index .NetworkSettings.Networks "%s").IPAddress}}' % self._net,
                          name, timeout=30).stdout.strip()
        if not ip:
            raise RuntimeError("allowlist proxy has no address on its network")
        deadline = time.monotonic() + 20  # wait until it listens
        while "READY" not in self._docker("logs", name, timeout=20, check=False).stdout:
            if time.monotonic() > deadline:
                raise RuntimeError("allowlist proxy did not start: " + self._docker("logs", name, check=False).stderr[-500:])
            time.sleep(0.2)
        return f"http://{ip}:3128"

    # Where the workspace CA is mounted in the agent's container (credential injection).
    TRUST_DIR = "/etc/hindfix-ca"
    SYSTEM_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
    _system_bundles: dict[str, str | None] = {}  # image -> its CA bundle (None: it has none)

    def _system_bundle(self, image: str) -> str | None:
        if image not in self._system_bundles:
            r = self._docker("run", *self._rt, "--rm", "--network", "none", "--entrypoint", "cat", image,
                             self.SYSTEM_BUNDLE, timeout=60, check=False)
            self._system_bundles[image] = r.stdout if r.returncode == 0 and "BEGIN CERTIFICATE" in r.stdout else None
        return self._system_bundles[image]

    def _make_trust(self, root: Path, image: str, hosts: Sequence[str]) -> list[str]:
        """Have the proxy make this workspace's CA (name-constrained to
        `hosts`; its key never leaves the proxy container) and return the
        `docker run` arguments that make the agent's container trust it: the
        system bundle plus the CA mounted over the image's (curl, OpenSSL,
        Python), and NODE_EXTRA_CA_CERTS (Node, Bun: Claude Code),
        SSL_CERT_FILE and REQUESTS_CA_BUNDLE (Python clients with their own
        bundle) pointing at it. Read-only: the agent can't change what it trusts."""
        from .models import parse_hosts

        names = parse_hosts(list(hosts), "inject hosts") or []
        r = self._docker("exec", self._proxy, "python3", "-c", self._proxy_code, "ca", *names, timeout=60, check=False)
        if r.returncode != 0 or "BEGIN CERTIFICATE" not in r.stdout:
            raise RuntimeError("allowlist proxy could not make the workspace CA: " + (r.stdout + r.stderr).strip()[-500:])
        ca = r.stdout
        trust = root / ".trust"
        trust.mkdir()
        system = self._system_bundle(image)
        write_fresh(trust / "ca.pem", ca.encode())
        write_fresh(trust / "bundle.pem", ((system or "").rstrip("\n") + "\n" + ca).lstrip().encode())
        self._intercept = list(names)
        args = ["-v", f"{trust}:{self.TRUST_DIR}:ro"]
        if system is not None:
            args += ["-v", f"{trust / 'bundle.pem'}:{self.SYSTEM_BUNDLE}:ro"]
        for k, v in (("NODE_EXTRA_CA_CERTS", "ca.pem"), ("SSL_CERT_FILE", "bundle.pem"),
                     ("REQUESTS_CA_BUNDLE", "bundle.pem")):
            args += ["-e", f"{k}={self.TRUST_DIR}/{v}"]
        return args

    def set_phase(self, ws: Workspace, phase: str, hosts: Sequence[str] | None = None,
                  registries: bool = False, inject: Inject | None = None) -> None:
        """network = "allowlist": switch the proxy to this phase's hosts (it
        drops every open connection first and confirms), and for the tests
        phase also take the container off its network, so it has nothing but
        loopback. Raises if the switch can't be confirmed: the workspace must
        not go on with the previous phase's hosts.

        `inject` (agent phase): for each of its names set in this process's
        environment, the agent gets a fresh placeholder (ws.placeholders) and
        the proxy the real value, which it swaps in on requests to the
        intercepted hosts (those of inject.hosts the phase allows; the
        workspace must have been opened with them in `intercept`). Every other
        phase switch makes the proxy forget the credentials."""
        _check_phase(phase)
        ws.placeholders = {}
        if self.network != "allowlist" or not self._container or not self._proxy:
            self.phase = phase  # bridge / none: the same network throughout, as configured
            return
        allow = phase_hosts(phase, self.install_hosts, self.agent_hosts, hosts, registries)
        from .models import parse_hosts
        from .netproxy import allowed

        allow = parse_hosts(allow, f"{phase} hosts") or []  # only names reach the proxy's command line
        spec: dict = {}
        placeholders: dict[str, str] = {}
        if inject is not None and phase == "agent":
            missing = [h for h in inject.hosts if h not in self._intercept]
            if missing:
                raise RuntimeError(f"credential injection for {missing[0]}: open the workspace with "
                                   "intercept=<the inject hosts> so it gets a CA for them")
            creds = {}
            for name in inject.names:
                if os.environ.get(name):
                    placeholders[name] = placeholder_for(os.environ[name])
                    creds[placeholders[name]] = os.environ[name]
            # hosts the phase doesn't allow are unreachable anyway: nothing to intercept there
            spec = {"intercept": {h: list(inject.endpoints) for h in inject.hosts if allowed(h, allow)},
                    "creds": creds}
        self._gen += 1
        # the spec (with the credentials) goes on stdin, never on a command line
        r = self._docker("exec", "-i", self._proxy, "python3", "-c", self._proxy_code, "control", str(self._gen),
                         phase, ",".join(allow) or "-", timeout=30, check=False,
                         input=json.dumps(spec) + "\n")
        if r.returncode != 0 or not r.stdout.startswith(f"OK {self._gen} "):
            raise RuntimeError(f"allowlist proxy did not switch to the {phase} phase: "
                               + (r.stdout + r.stderr).strip()[-500:])
        ws.placeholders = placeholders
        if phase == "tests" and not self._offline:
            self._docker("network", "disconnect", "--force", self._net, self._container, timeout=60)
            self._offline = True
        elif phase != "tests" and self._offline:
            if self._rt:
                # gVisor's network stack is set up once, at container start: a
                # reconnected container would stay offline. Fail loudly instead.
                raise RuntimeError(f"under [sandbox] runtime = {self.runtime!r} a workspace can't go back "
                                   f"online after the tests phase (asked for {phase!r})")
            self._docker("network", "connect", self._net, self._container, timeout=60)
            self._offline = False
        self.phase = phase

    # where each phase's allowlist is set, for the blocked-access note
    _PHASE_KEYS = {
        "start": "nothing is allowed before the first phase",
        "install": "[sandbox] install_hosts",
        "agent": "the agent's allow_hosts in [agents.<name>], or [sandbox] agent_hosts",
        "tests": "tests get no network",
    }

    def blocked(self) -> dict[str, list[str]]:
        """What the open workspace's proxy refused so far, by phase."""
        if not self._proxy:
            return {}
        logs = self._docker("logs", self._proxy, timeout=30, check=False).stdout
        out: dict[str, set[str]] = {}
        for ln in logs.splitlines():
            parts = ln.split(" ", 2)
            if parts[0] == "DENY" and len(parts) == 3:
                out.setdefault(parts[1], set()).add(parts[2])
        return {p: sorted(v) for p, v in out.items()}

    def _stop_proxy(self) -> None:
        if self._proxy:
            with contextlib.suppress(Exception):
                for phase, denied in self.blocked().items():
                    # "host METHOD /path (why)": a request the credential proxy refused
                    api = [d for d in denied if " /" in d or d.endswith("malformed request")]
                    hosts = [d for d in denied if d not in api]
                    for items, what, key in ((hosts, "blocked network access", self._PHASE_KEYS.get(
                                                  phase, "see [sandbox] in hindfix.toml")),
                                             (api, "refused model API requests",
                                              "endpoints: [agents.<name>] inject_endpoints; only the "
                                              "key hindfix gave the agent is let through")):
                        if items:
                            print(f"hindfix: {what} during {phase}: " + ", ".join(items[:10])
                                  + ("" if len(items) <= 10 else f" and {len(items) - 10} more")
                                  + f" ({key})", file=sys.stderr)
            with contextlib.suppress(Exception):
                self._docker("rm", "-f", self._proxy, timeout=60, check=False)
            self._proxy = None
        if self._net:
            with contextlib.suppress(Exception):
                self._docker("network", "rm", self._net, timeout=60, check=False)
            self._net = None

    # ------------------------------------------------------------ docker CLI

    def _client_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Env for the docker CLI itself: enough to find its config/context."""
        e = {k: v for k, v in os.environ.items()
             if k in ("PATH", "HOME", "USER", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")}
        e.update(extra or {})
        return e

    def _docker(self, *args: str, timeout: float = 120, check: bool = True,
                input: str | None = None) -> subprocess.CompletedProcess:
        stdin = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
        proc = subprocess.run([self.docker, *args], env=self._client_env(), capture_output=True,
                              text=True, errors="replace", timeout=timeout, **stdin)
        if check and proc.returncode != 0:
            raise RuntimeError(f"docker {args[0]} failed ({proc.returncode}): {proc.stderr.strip()[-2000:]}")
        return proc

    def _signal_all(self, sig: str) -> bool:
        """Signal every process the host uid owns in the container (all but the
        root keepalive). Delivering it needs a new process in the container; if
        that can't start (e.g. the container is at its pids limit), the
        container is paused instead, so nothing in it runs while hindfix
        captures the patch. Returns False when it had to pause."""
        if not self._container or self._paused:
            return not self._paused
        if self._exec_user == "0:0":
            # commands run as root here (gVisor), and root's kill -1 would also
            # take the keepalive, ending the container: spare it by pid. Three
            # rounds catch what forks while the first is under way.
            keep = self._keepalive or 0
            script = ("for i in 1 2 3; do for d in /proc/[0-9]*; do p=${d#/proc/}; "
                      f'case "$p" in 1|{keep}|"$$") ;; *) kill -{sig} "$p" 2>/dev/null;; esac; done; done; true')
        else:
            script = f"kill -{sig} -1 2>/dev/null; true"
        try:
            r = self._docker("exec", "--user", self._exec_user, self._container,
                             "/bin/sh", "-c", script, timeout=20, check=False)
            ok = r.returncode == 0
        except Exception:  # noqa: BLE001 - any failure to deliver means: freeze instead
            ok = False
        if not ok:
            self._pause()
        return ok

    def _find_keepalive(self) -> int | None:
        """Pid of the container's keepalive: the only child of its init (pid 1)
        right after start, before anything else runs there."""
        r = self._docker("exec", "--user", "0:0", self._container, "/bin/sh", "-c",
                         'for d in /proc/[0-9]*; do read -r s < "$d/stat" 2>/dev/null && echo "$s"; done',
                         timeout=20, check=False)
        kids = []
        for line in r.stdout.splitlines():
            # pid (comm) state ppid ...: comm may hold spaces, so split after ")"
            pid, _, rest = line.partition(" (")
            fields = rest.rpartition(") ")[2].split()
            if len(fields) >= 2 and fields[1] == "1" and pid.isdigit():
                kids.append(int(pid))
        if len(kids) != 1:
            raise RuntimeError(f"can't find the sandbox container's keepalive (children of init: {kids})")
        return kids[0]

    def _pause(self) -> None:
        with contextlib.suppress(Exception):
            self._docker("pause", self._container, timeout=30, check=False)
        self._paused = True

    # ------------------------------------------------------------ paths

    def to_container(self, value: str) -> str:
        for host, cont in self._maps:
            value = value.replace(host, cont)
        return value

    # ------------------------------------------------------------ run

    def run(
        self,
        cmd: str,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: float = 600,
    ) -> RunResult:
        start = time.monotonic()
        if not self._container:
            return RunResult(cmd, 127, "", "hindfix: no container: run() needs an open workspace", 0.0, False)
        if self._paused:
            return RunResult(cmd, 125, "", "hindfix: container is paused (its processes could not be "
                             "stopped), no further commands run in this workspace", 0.0, False)
        env = {k: self.to_container(v) for k, v in (env or {}).items()}
        # Values travel through the docker client's own environment (`-e NAME`),
        # never on its command line, so tokens don't show up in `ps`.
        args = [self.docker, "exec", "-i", "--user", self._exec_user,
                "--workdir", self.to_container(str(cwd))]
        client = self._client_env()
        by_name = {}
        for k, v in env.items():
            if k in client:  # a name the docker CLI needs itself (HOME, PATH, USER): pass the value inline
                args += ["-e", f"{k}={v}"]
            else:
                args += ["-e", k]
                by_name[k] = v
        args += [self._container, "/bin/sh", "-c", self.to_container(cmd)]
        try:
            proc = subprocess.Popen(args, env={**client, **by_name}, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            return RunResult(cmd, 127, "", f"hindfix: failed to start docker exec: {e}", time.monotonic() - start, False)
        out, err = _TailBuffer(proc.stdout), _TailBuffer(proc.stderr)
        timed_out = False
        over: str | None = None  # disk use, when the workspace reached its cap
        deadline = start + timeout
        self._next_walk = 0.0
        while True:
            left = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=min(left, self.DISK_POLL_S) if self.disk_limit else left)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                over = self._disk_over()
                if over:
                    break
        if over:
            # stop it now (no SIGINT grace: it would only keep writing)
            if self._signal_all("KILL"):
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=10)
            if proc.poll() is None:
                _killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        elif timed_out:
            # one command at a time per container, so signal everything in it;
            # SIGINT first so agents still print their result JSON
            for sig in ("INT", "TERM"):
                if not self._signal_all(sig):
                    break  # paused: nothing in the container runs any more
                try:
                    proc.wait(timeout=KILL_GRACE_S)
                    break
                except subprocess.TimeoutExpired:
                    pass
            if not self._paused:
                self._signal_all("KILL")
            try:
                # a frozen exec never returns on its own: don't wait long for it
                proc.wait(timeout=1 if self._paused else 10)
            except subprocess.TimeoutExpired:
                _killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        # background jobs the command left behind die with it, as on the local backend
        if not self._paused:
            self._signal_all("KILL")
        deadline = time.monotonic() + 5
        for buf, st in ((out, proc.stdout), (err, proc.stderr)):
            if buf.join(max(0.0, deadline - time.monotonic())):
                with contextlib.suppress(OSError):
                    st.close()  # type: ignore[union-attr]
        if not timed_out and not over:
            # a command that filled the disk and exited before the next check
            self._next_walk = 0.0
            over = self._disk_over()
        code = None if timed_out else proc.returncode
        stderr = err.text()
        if over:
            stderr += (f"\nhindfix: the workspace reached its disk limit ({over}); every process in it was "
                       "stopped ([sandbox] disk_limit)\n")
        return RunResult(cmd=cmd, exit_code=code, stdout=out.text(), stderr=stderr,
                         duration_s=time.monotonic() - start, timed_out=timed_out,
                         limit=REJECT_DISK_LIMIT if over else None)

    def _disk_over(self) -> str | None:
        """None while the open workspace is under its disk limit, else a short
        description of its use."""
        if self._root is None or not self.disk_limit:
            return None
        now = time.monotonic()
        if now < self._next_walk:
            return None
        used = tree_usage(self._root, stop_after=self.disk_limit)
        # space the walks out: a big tree must not keep the host busy counting
        self._next_walk = time.monotonic() + max(self.DISK_WALK_MIN_S, 3 * (time.monotonic() - now))
        if used > self.disk_limit:
            return f"over {_human(used)} used, limit {_human(self.disk_limit)}"
        return None

    def reap(self, ws: Workspace) -> list[int]:
        if not self._container or self._paused:
            return []
        # everything but init, the keepalive and the listing shell itself
        r = self._docker("exec", "--user", self._exec_user, self._container, "/bin/sh", "-c",
                         "for p in /proc/[0-9]*; do n=${p#/proc/}; [ $n != 1 ] && [ $n != %d ] && [ $n != $$ ] "
                         "&& echo $n; done" % (self._keepalive or 0),
                         timeout=20, check=False)
        pids = [int(x) for x in r.stdout.split() if x.isdigit()]
        # the listing shell's own children (the `[`/echo builtins) are not separate processes
        if pids:
            self._signal_all("KILL")
        return pids

    # ------------------------------------------------------------ workspace

    @contextlib.contextmanager
    def _workspace(self, image_setup: Sequence[str], trusted: bool, intercept: Sequence[str] = ()) -> Iterator[Workspace]:
        if self._active:
            raise RuntimeError("a workspace is already open on this sandbox (one at a time)")
        from .images import agent_image

        image = agent_image(self.python, list(image_setup), node=self.node)  # build/reuse before creating anything
        self._active = True
        root: Path | None = None
        try:
            root = Path(tempfile.mkdtemp(prefix="hindfix-ws-", dir=_docker_ws_base())).resolve()
            self._root = root  # everything under it counts: the mounts, the private pip cache, git metadata
            ws = Workspace(root=root, workspace=root / "workspace", venv=root / "venv", task_dir=root / "task",
                           home=root / "home", token=secrets.token_hex(16),
                           agent_workspace=CONTAINER_PATHS["workspace"])
            (root / OWNER_FILE).write_text(str(os.getpid()))
            for name in CONTAINER_PATHS:
                (root / name).mkdir()
            pip_cache = _pip_cache_dir()
            if not trusted:
                # Agent code runs here (in the agent phase, or as the patch under
                # test): give it a private copy so nothing it writes into the cache
                # reaches another task's install.
                private = root / ".pip-cache"
                shutil.copytree(pip_cache, private, symlinks=True)
                pip_cache = private
            self._maps = sorted(
                [(str(root / name), cpath) for name, cpath in CONTAINER_PATHS.items()]
                + [(str(pip_cache), CONTAINER_PIP_CACHE)],
                key=lambda m: -len(m[0]))
            name = f"hindfix-{ws.token[:12]}"
            # PID 1 is tini (--init, reaps orphans) and the keepalive runs as root
            # with no capabilities; every command runs as the host uid via exec,
            # so `kill -1` from a command can reach everything but the keepalive.
            labels = ["--label", f"hindfix.owner={os.getpid()}", "--label", f"hindfix.host={socket.gethostname()}"]
            if self.network == "allowlist":
                proxy = self._start_proxy(ws.token, labels)
                # no route out, no DNS: the proxy resolves names, the agent can't
                net = ["--network", self._net, "--dns", "127.0.0.1"]
                for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                    net += ["-e", f"{k}={proxy}"]
                net += ["-e", "NO_PROXY=", "-e", "no_proxy=",
                        # Node's built-in fetch (corepack, some CLIs) ignores the
                        # variables above unless told to (Node >= 22.21)
                        "-e", "NODE_USE_ENV_PROXY=1"]
                if intercept:
                    net += self._make_trust(root, image, intercept)
            else:
                net = ["--network", self.network]
            args = ["run", *self._rt, "-d", "--rm", "--init", "--name", name, "--hostname", "hindfix", *net, *labels,
                    "--label", f"hindfix.root={root}",
                    "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                    # only the mounted workspace pieces are writable; tmpfs is
                    # RAM (it counts against --memory), so cap it too
                    "--read-only", "--tmpfs", "/run:size=64m", "--tmpfs", "/var/tmp:size=256m"]
            if self.memory:
                args += ["--memory", str(self.memory)]
            if self.cpus:
                args += ["--cpus", str(self.cpus)]
            if self.pids_limit:
                args += ["--pids-limit", str(self.pids_limit)]
            for host, cont in self._maps:
                args += ["-v", f"{host}:{cont}"]
            args += ["--entrypoint", "sleep", image, "infinity"]
            self._docker(*args, timeout=120)
            self._container = name
            self._keepalive = self._find_keepalive()
            yield ws
        finally:
            if self._container:
                with contextlib.suppress(Exception):
                    self._docker("rm", "-f", self._container, timeout=60, check=False)
            self._stop_proxy()
            self._container = None
            self._keepalive = None
            self.phase, self._offline = None, False
            self._intercept = []
            self._paused = False
            self._maps = []
            self._root = None
            if root is not None:
                _force_rmtree(root)
            self._active = False

    def workspace(self, image_setup: Sequence[str] = (), trusted: bool = False,
                  intercept: Sequence[str] = ()) -> contextlib.AbstractContextManager[Workspace]:
        return self._workspace(image_setup, trusted, intercept)

    # ------------------------------------------------------------ venv

    def create_venv(self, ws: Workspace, python: str) -> RunResult:
        python = python.strip()
        exe = f"python{python}" if re.fullmatch(r"\d+(\.\d+)*", python) else python
        env = {"PATH": ":".join(CONTAINER_PATH[1:]), "HOME": str(ws.home), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
        return self.run(f"{shlex.quote(exe)} -m venv {shlex.quote(str(ws.venv))}", cwd=ws.root / "tmp", env=env, timeout=120)

    # ------------------------------------------------------------ env

    def env(
        self,
        ws: Workspace,
        passthrough: Sequence[str] = (),
        home: str = "temp",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        if home not in ("temp", "host"):
            raise ValueError(f"home must be 'temp' or 'host', got {home!r}")
        # home = "host" can't apply in a container: the host HOME is never mounted.
        # Agents that need a login get it from an env var (e.g. CLAUDE_CODE_OAUTH_TOKEN).
        e: dict[str, str] = {
            "PATH": ":".join(CONTAINER_PATH),
            "VIRTUAL_ENV": str(ws.venv),
            "HOME": str(ws.home),
            "USER": "hindfix",
            "LOGNAME": "hindfix",
            "PIP_CACHE_DIR": CONTAINER_PIP_CACHE,  # shared (trusted) or a private copy
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HINDFIX_WORKSPACE": str(ws.workspace),
            "HINDFIX_PROMPT_FILE": str(ws.prompt_file),
            "TMPDIR": str(ws.root / "tmp"),
            "HINDFIX_WS_TOKEN": ws.token,
            # Colima/virtiofs shows mount points as root-owned, which trips git's
            # dubious-ownership check; the container holds nothing but the workspace
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "safe.directory",
            "GIT_CONFIG_VALUE_0": "*",
        }
        e.update(_passthrough(ws, passthrough))
        if extra:
            e.update(extra)
        return e  # host paths; run() maps them to container paths


class DockerUnavailable(RuntimeError):
    """The docker backend was chosen but Docker can't be used. str() is one
    line that says why and what to do."""

    def __init__(self, why: str, fix: str | None = None) -> None:
        ctx = os.environ.get("DOCKER_CONTEXT", "") if not os.environ.get("DOCKER_HOST") else ""
        start = (f"colima start -p {ctx[len('colima-'):]}" if ctx.startswith("colima-") and len(ctx) > 7
                 else "colima start")
        fix = fix or f"Start Docker (e.g. `{start}`) and retry"
        super().__init__(
            f"Docker is not available: {why}. {fix}, or run on this "
            "machine without a sandbox with --sandbox local (agents other than oracle and noop then also "
            "need --unsafe-local or [sandbox] allow_unsafe_local = true).")


def use_docker_context(name: str) -> None:
    """Point this process's docker CLI calls (the sandbox's and image builds')
    at Docker context `name`, unless DOCKER_HOST or DOCKER_CONTEXT is already
    set in the environment: an explicit choice there wins."""
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        return
    docker = shutil.which("docker")
    if docker:
        try:
            r = subprocess.run([docker, "context", "inspect", name], capture_output=True, text=True,
                               timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            r = None
        if r is not None and r.returncode != 0:
            hint = (f" (start it with `colima start -p {name[len('colima-'):]}`)"
                    if name.startswith("colima-") else "")
            raise DockerUnavailable(f"[sandbox] docker_context {name!r} does not exist{hint}")
    os.environ["DOCKER_CONTEXT"] = name


def default_sandbox(config=None) -> Sandbox:  # noqa: ANN001 - models.Config (no import cycle)
    """The backend selected by hindfix.toml [sandbox] backend: "docker" (default) or "local".
    Raises DockerUnavailable when docker is selected but can't be used."""
    if config is None:
        from .models import load_config

        config = load_config()
    sc = getattr(config, "sandbox", None)
    if sc is not None and sc.backend == "docker":
        if sc.docker_context:
            use_docker_context(sc.docker_context)
        node = config.repo.node if config.repo.profile.env_setup != "venv" else None
        if sc.network not in ("allowlist", "bridge", "none"):
            raise ValueError(f"unknown [sandbox] network {sc.network!r}: use allowlist, bridge or none")
        return DockerSandbox(python=config.repo.python, network=sc.network, memory=sc.memory,
                             cpus=sc.cpus, pids_limit=sc.pids_limit, node=node,
                             install_hosts=sc.install_hosts, agent_hosts=sc.agent_hosts,
                             disk_limit=sc.disk_limit, runtime=sc.runtime)
    if sc is not None and sc.backend not in ("local", ""):
        raise ValueError(f"unknown sandbox backend {sc.backend!r}: use local or docker")
    return LocalSandbox()


def _make_writable_tree(path: Path) -> None:
    """Best effort: give the owner rwx on every directory and w on every file
    under `path` (top-down, so unreadable directories become listable)."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        return
    if stat.S_ISDIR(st.st_mode):
        with contextlib.suppress(OSError):
            os.chmod(path, st.st_mode | stat.S_IRWXU)
        try:
            names = os.listdir(path)
        except OSError:
            return
        for name in names:
            _make_writable_tree(Path(path) / name)
    else:
        with contextlib.suppress(OSError):
            os.chmod(path, st.st_mode | stat.S_IWUSR)


def _force_rmtree(path: Path) -> None:
    """rmtree that also copes with read-only files/directories an agent may
    have created. Never raises."""

    def on_error(func, p, _exc) -> None:  # noqa: ANN001
        # Make the entry and its parent writable, then retry once.
        for q in (os.path.dirname(p), p):
            with contextlib.suppress(OSError, NotImplementedError):
                mode = os.lstat(q).st_mode
                if stat.S_ISLNK(mode):
                    continue  # never change what a link points at
                os.chmod(q, mode | stat.S_IRWXU)
        with contextlib.suppress(OSError):
            func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=on_error)  # type: ignore[call-arg]
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=on_error)
    if os.path.lexists(path):
        _make_writable_tree(Path(path))
        shutil.rmtree(path, ignore_errors=True)


def _pip_cache_dir() -> Path:
    p = Path(os.environ.get("HINDFIX_PIP_CACHE") or Path.home() / ".cache" / "hindfix" / "pip")
    p.mkdir(parents=True, exist_ok=True)
    return p


class _TailBuffer:
    """Drains a pipe in a thread, keeping only the last `cap` bytes."""

    def __init__(self, stream, cap: int | None = None) -> None:  # noqa: ANN001
        self._stream = stream
        self._cap = cap or OUTPUT_CAP
        self._buf = bytearray()
        self._dropped = 0
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        fd = self._stream.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
            if len(self._buf) > 2 * self._cap:
                excess = len(self._buf) - self._cap
                del self._buf[:excess]
                self._dropped += excess

    def join(self, timeout: float | None) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def text(self) -> str:
        data = bytes(self._buf)
        dropped = self._dropped
        if len(data) > self._cap:
            dropped += len(data) - self._cap
            data = data[-self._cap:]
        out = data.decode("utf-8", errors="replace")
        if dropped:
            out = f"[hindfix: {dropped} earlier bytes of output truncated]\n" + out
        return out


def _user_name() -> str:
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


def _killpg(pgid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, sig)


class LocalSandbox(Sandbox):
    """No-container backend: temp dirs, per-workspace venv, scrubbed env, temp
    HOME, process-group kill on timeout. Shared pip cache at
    ~/.cache/hindfix/pip (override with HINDFIX_PIP_CACHE)."""

    def __init__(self) -> None:
        self._active = False
        sweep_stale_workspaces()

    # ------------------------------------------------------------ run

    def run(
        self,
        cmd: str,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: float = 600,
    ) -> RunResult:
        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                ["/bin/sh", "-c", cmd],
                cwd=str(cwd),
                env=dict(env or {}),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # own process group => killpg reaches grandchildren
            )
        except OSError as e:  # e.g. cwd missing
            return RunResult(cmd, 127, "", f"hindfix: failed to start command: {e}",
                             time.monotonic() - start, False)
        pgid = proc.pid  # session leader: pgid == pid
        out = _TailBuffer(proc.stdout)
        err = _TailBuffer(proc.stderr)
        timed_out = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            # SIGINT first: agents like `claude -p` end the turn and still print
            # their result JSON (cost, tokens) on SIGINT; SIGTERM loses it.
            for sig in (signal.SIGINT, signal.SIGTERM):
                _killpg(pgid, sig)
                try:
                    proc.wait(timeout=KILL_GRACE_S)
                    break
                except subprocess.TimeoutExpired:
                    pass
            _killpg(pgid, signal.SIGKILL)
            proc.wait()
        # The leader is gone. Kill anything it left running in its group
        # (background jobs, daemons) so they neither outlive the run nor hold
        # our pipes open. Processes that called setsid() themselves escape this.
        _killpg(pgid, signal.SIGKILL)
        # If an escaped process still holds a pipe, give up on the rest of its
        # output: the daemon reader thread keeps the fd until that process
        # exits (we must not close an fd another thread is blocked reading,
        # or the number could be reused under it).
        deadline = time.monotonic() + 5
        for buf, s in ((out, proc.stdout), (err, proc.stderr)):
            if buf.join(max(0.0, deadline - time.monotonic())):
                with contextlib.suppress(OSError):
                    s.close()  # type: ignore[union-attr]
        return RunResult(
            cmd=cmd,
            exit_code=None if timed_out else proc.returncode,
            stdout=out.text(),
            stderr=err.text(),
            duration_s=time.monotonic() - start,
            timed_out=timed_out,
        )

    # ------------------------------------------------------------ workspace

    @contextlib.contextmanager
    def _workspace(self) -> Iterator[Workspace]:
        if self._active:
            raise RuntimeError("a workspace is already open on this sandbox (one at a time)")
        self._active = True
        root: Path | None = None
        try:
            root = Path(tempfile.mkdtemp(prefix="hindfix-ws-")).resolve()
            ws = Workspace(
                root=root,
                workspace=root / "workspace",
                venv=root / "venv",
                task_dir=root / "task",
                home=root / "home",
                token=secrets.token_hex(16),
            )
            (root / OWNER_FILE).write_text(str(os.getpid()))
            for d in (ws.workspace, ws.task_dir, ws.home, root / "tmp"):
                d.mkdir()
            yield ws
        finally:
            if root is not None:
                reap_workspace(ws)
                _force_rmtree(root)
            self._active = False

    def workspace(self, image_setup: Sequence[str] = (), trusted: bool = False,
                  intercept: Sequence[str] = ()) -> contextlib.AbstractContextManager[Workspace]:
        return self._workspace()  # local backend: agents run their own setup; no isolation to vary

    # ------------------------------------------------------------ venv

    def create_venv(self, ws: Workspace, python: str) -> RunResult:
        python = python.strip()
        name = f"python{python}" if re.fullmatch(r"\d+(\.\d+)*", python) else python
        if os.sep in name:
            exe = name if os.access(name, os.X_OK) and not os.path.isdir(name) else None
        else:
            exe = shutil.which(name)
        cmd = f"{shlex.quote(exe or name)} -m venv {shlex.quote(str(ws.venv))}"
        if exe is None:
            return RunResult(cmd, 127, "", f"hindfix: python interpreter {name!r} not found "
                             f"(from python = {python!r})", 0.0, False)
        env = {
            "PATH": ":".join(SYSTEM_PATH),
            "HOME": str(ws.home),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        return self.run(cmd, cwd=ws.root, env=env, timeout=120)

    # ------------------------------------------------------------ env

    def env(
        self,
        ws: Workspace,
        passthrough: Sequence[str] = (),
        home: str = "temp",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        if home not in ("temp", "host"):
            raise ValueError(f"home must be 'temp' or 'host', got {home!r}")
        path = [str(ws.venv / "bin"), *SYSTEM_PATH]
        host_path = os.environ.get("PATH", "")
        for tool in ("git", "claude"):
            found = shutil.which(tool, path=host_path)
            if found:
                d = os.path.dirname(found)
                if d not in path:
                    path.append(d)
        e: dict[str, str] = {
            "PATH": ":".join(path),
            "VIRTUAL_ENV": str(ws.venv),
            "HOME": str(ws.home) if home == "temp" else os.environ.get("HOME", str(Path.home())),
            # identity, not secrets: keychain-backed logins (e.g. claude) look up by user
            "USER": _user_name(),
            "LOGNAME": _user_name(),
            "PIP_CACHE_DIR": str(_pip_cache_dir()),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "HINDFIX_WORKSPACE": str(ws.workspace),
            "HINDFIX_PROMPT_FILE": str(ws.prompt_file),
            # temp files stay inside the workspace root and are deleted with it
            "TMPDIR": str(ws.root / "tmp"),
            "HINDFIX_WS_TOKEN": ws.token,
        }
        e.update(_passthrough(ws, passthrough))
        if extra:
            e.update(extra)
        return e
