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
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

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


@dataclass
class Workspace:
    root: Path
    workspace: Path
    venv: Path
    task_dir: Path
    home: Path
    # Random per-workspace token, exported to every process as REWIND_WS_TOKEN
    # so processes that escaped their group can still be found and reaped.
    token: str = ""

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
            target.write_bytes(blob.stdout)
            if mode == "100755":
                target.chmod(target.stat().st_mode | 0o111)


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
    exactly one commit with a fixed neutral identity ("rewind
    <rewind@localhost>") and message "base". No remotes, no tags."""
    dest = Path(dest)
    env = _isolated_git_env()
    base = [
        "git",
        "-c", "user.name=rewind",
        "-c", "user.email=rewind@localhost",
        "-c", "commit.gpgsign=false",
        "-c", "tag.gpgsign=false",
        "-c", "init.defaultBranch=main",
        "-c", "core.hooksPath=/dev/null",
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


def host_git(dest: Path, *args: str, timeout: float = 300) -> subprocess.CompletedProcess:
    """Run the host's git (absolute path, isolated config, hooks off) in dest.
    Used for steps the agent must not influence: patch capture and integrity
    checks. A `git` the agent planted on PATH (e.g. in the venv) is not used."""
    exe = shutil.which("git", path=os.environ.get("PATH", ":".join(SYSTEM_PATH))) or "/usr/bin/git"
    return subprocess.run(
        [exe, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "user.name=rewind", "-c", "user.email=rewind@localhost", "-C", str(dest), *args],
        env=_isolated_git_env(), capture_output=True, timeout=timeout,
    )


def reap_workspace(ws: Workspace) -> list[int]:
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
                if f"REWIND_WS_TOKEN={ws.token}" in line:
                    with contextlib.suppress(ValueError):
                        pids.add(int(line.split(None, 1)[0]))
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    if os.path.exists(lsof):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            out = subprocess.run([lsof, "-t", "+D", str(ws.root)], capture_output=True,
                                 text=True, timeout=60)
            pids.update(int(p) for p in out.stdout.split() if p.isdigit())
    pids.discard(os.getpid())
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return sorted(pids)


OWNER_FILE = ".rewind-owner"  # pid of the rewind process that created the workspace


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep_stale_workspaces(max_age_s: float = 3600) -> list[Path]:
    """Delete workspaces left behind by a rewind process that was killed
    (SIGKILL, closed terminal). A workspace is stale when its owner pid is
    dead, or it has no owner file and is older than max_age_s. Workspaces of
    live rewind processes are never touched."""
    removed = []
    for root in Path(tempfile.gettempdir()).glob("rewind-ws-*"):
        owner = root / OWNER_FILE
        try:
            if owner.exists():
                stale = not _alive(int(owner.read_text().strip() or 0))
            else:
                stale = time.time() - root.stat().st_mtime > max_age_s
        except (OSError, ValueError):
            continue
        if stale:
            reap_workspace(Workspace(root, root / "workspace", root / "venv", root / "task", root / "home"))
            _force_rmtree(root)
            removed.append(root)
    return removed


def default_sandbox() -> Sandbox:
    """The backend selected for this run. Today always LocalSandbox."""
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
            with contextlib.suppress(OSError):
                os.chmod(q, os.lstat(q).st_mode | stat.S_IRWXU)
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
    p = Path(os.environ.get("REWIND_PIP_CACHE") or Path.home() / ".cache" / "rewind" / "pip")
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
            out = f"[rewind: {dropped} earlier bytes of output truncated]\n" + out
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
    ~/.cache/rewind/pip (override with REWIND_PIP_CACHE)."""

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
            return RunResult(cmd, 127, "", f"rewind: failed to start command: {e}",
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
            root = Path(tempfile.mkdtemp(prefix="rewind-ws-")).resolve()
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

    def workspace(self) -> contextlib.AbstractContextManager[Workspace]:
        return self._workspace()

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
            return RunResult(cmd, 127, "", f"rewind: python interpreter {name!r} not found "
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
            "REWIND_WORKSPACE": str(ws.workspace),
            "REWIND_PROMPT_FILE": str(ws.prompt_file),
            # temp files stay inside the workspace root and are deleted with it
            "TMPDIR": str(ws.root / "tmp"),
            "REWIND_WS_TOKEN": ws.token,
        }
        for name in passthrough:
            if name in os.environ:
                e[name] = os.environ[name]
        if extra:
            e.update(extra)
        return e
