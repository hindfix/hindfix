"""Tests for hindfix.sandbox (LocalSandbox + host-side git tree helpers)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from hindfix.sandbox import (
    LocalSandbox,
    RunResult,
    default_sandbox,
    export_tree,
    init_single_commit,
    overlay_files,
)


@pytest.fixture
def sb() -> LocalSandbox:
    return LocalSandbox()


@pytest.fixture(autouse=True)
def _pip_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HINDFIX_PIP_CACHE", str(tmp_path / "pipcache"))


# ---------------------------------------------------------------- run


def test_local_backend_selects_local_sandbox():
    from hindfix.models import Config, SandboxConfig

    assert isinstance(default_sandbox(Config(sandbox=SandboxConfig(backend="local"))), LocalSandbox)


def test_run_captures_output_and_exit_code(sb, tmp_path):
    r = sb.run("echo out; echo err >&2; exit 3", cwd=tmp_path, env={"PATH": "/usr/bin:/bin"})
    assert isinstance(r, RunResult)
    assert r.stdout == "out\n"
    assert r.stderr == "err\n"
    assert r.exit_code == 3
    assert not r.timed_out
    assert r.duration_s >= 0


def test_run_respects_cwd_and_exact_env(sb, tmp_path, monkeypatch):
    monkeypatch.setenv("HINDFIX_TEST_SENTINEL", "leak")
    r = sb.run('pwd -P; echo "[$HINDFIX_TEST_SENTINEL]"', cwd=tmp_path, env={"PATH": "/bin"})
    lines = r.stdout.splitlines()
    assert Path(lines[0]) == tmp_path.resolve()
    assert lines[1] == "[]"


def test_run_decodes_invalid_utf8(sb, tmp_path):
    r = sb.run(r"printf '\377ok'", cwd=tmp_path, env={"PATH": "/usr/bin:/bin"})
    assert r.exit_code == 0
    assert r.stdout.endswith("ok")


def test_run_missing_cwd_does_not_raise(sb, tmp_path):
    r = sb.run("true", cwd=tmp_path / "nope", env={})
    assert r.exit_code == 127


def _pid_dead(pid: int, wait_s: float = 3.0) -> bool:
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        # It may be a zombie awaiting reaping by launchd/init; check state.
        ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        if not ps.stdout.strip() or ps.stdout.strip().startswith("Z"):
            return True
        time.sleep(0.1)
    return False


def test_timeout_kills_whole_process_group(sb, tmp_path):
    pidfile = tmp_path / "pid"
    t0 = time.monotonic()
    r = sb.run(
        f"sleep 60 & echo $! > {pidfile}; sleep 60",
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
        timeout=1,
    )
    elapsed = time.monotonic() - t0
    assert r.timed_out
    assert r.exit_code is None
    assert elapsed < 6, elapsed
    pid = int(pidfile.read_text().strip())
    assert _pid_dead(pid), f"grandchild {pid} still alive"


def test_background_leftovers_killed_after_normal_exit(sb, tmp_path):
    pidfile = tmp_path / "pid"
    t0 = time.monotonic()
    r = sb.run(f"sleep 60 & echo $! > {pidfile}; echo done", cwd=tmp_path,
               env={"PATH": "/usr/bin:/bin"}, timeout=30)
    assert r.exit_code == 0 and "done" in r.stdout
    assert time.monotonic() - t0 < 6
    assert _pid_dead(int(pidfile.read_text().strip()))


def test_output_is_capped(sb, tmp_path, monkeypatch):
    import hindfix.sandbox as sbmod

    monkeypatch.setattr(sbmod, "OUTPUT_CAP", 1000)
    r = sb.run("i=0; while [ $i -lt 2000 ]; do echo 0123456789; i=$((i+1)); done; echo END",
               cwd=tmp_path, env={"PATH": "/usr/bin:/bin"})
    assert r.exit_code == 0
    assert r.stdout.endswith("END\n")
    assert "truncated" in r.stdout
    assert len(r.stdout) < 1200


# ---------------------------------------------------------------- workspace


def test_workspace_layout_and_removal(sb):
    with sb.workspace() as ws:
        root = ws.root
        assert ws.workspace.is_dir() and ws.task_dir.is_dir() and ws.home.is_dir()
        assert ws.venv == root / "venv" and not ws.venv.exists()
        assert ws.prompt_file == ws.task_dir / "prompt.txt"
        assert root.name.startswith("hindfix-ws-")
    assert not root.exists()


def test_workspace_removed_on_exception(sb):
    with pytest.raises(ValueError):
        with sb.workspace() as ws:
            root = ws.root
            raise ValueError("boom")
    assert not root.exists()
    # the sandbox is usable again afterwards
    with sb.workspace() as ws2:
        assert ws2.root.exists()


def test_workspace_removed_despite_readonly_contents(sb):
    with sb.workspace() as ws:
        root = ws.root
        d = ws.workspace / "ro" / "deep"
        d.mkdir(parents=True)
        f = d / "file.txt"
        f.write_text("x")
        f.chmod(0o444)
        d.chmod(0o555)
        (ws.workspace / "ro").chmod(0o500)
    assert not root.exists()


def test_second_concurrent_workspace_raises(sb):
    with sb.workspace():
        with pytest.raises(RuntimeError):
            with sb.workspace():
                pass


# ---------------------------------------------------------------- env


def test_env_isolation(sb, monkeypatch):
    monkeypatch.setenv("HINDFIX_TEST_SENTINEL", "secret")
    monkeypatch.setenv("HINDFIX_TEST_PASS", "ok")
    with sb.workspace() as ws:
        e = sb.env(ws)
        assert "HINDFIX_TEST_SENTINEL" not in e
        assert "HINDFIX_TEST_PASS" not in e
        assert e["HOME"] == str(ws.home)
        assert e["PATH"].split(":")[0] == str(ws.venv / "bin")
        assert e["VIRTUAL_ENV"] == str(ws.venv)
        assert e["HINDFIX_WORKSPACE"] == str(ws.workspace)
        assert e["HINDFIX_PROMPT_FILE"] == str(ws.prompt_file)
        assert e["PIP_CACHE_DIR"] == os.environ["HINDFIX_PIP_CACHE"]
        assert Path(e["PIP_CACHE_DIR"]).is_dir()
        assert e["LANG"] == e["LC_ALL"] == "C.UTF-8"
        git = shutil.which("git")
        if git:
            assert os.path.dirname(git) in e["PATH"].split(":")

        e2 = sb.env(ws, passthrough=["HINDFIX_TEST_PASS", "HINDFIX_NOT_SET_ANYWHERE"],
                    home="host", extra={"LANG": "en_US.UTF-8", "FOO": "bar"})
        assert e2["HINDFIX_TEST_PASS"] == "ok"
        assert "HINDFIX_NOT_SET_ANYWHERE" not in e2
        assert "HINDFIX_TEST_SENTINEL" not in e2
        assert e2["HOME"] == os.environ["HOME"]
        assert e2["LANG"] == "en_US.UTF-8" and e2["FOO"] == "bar"

        # and in an actual child process
        r = sb.run('echo "[$HINDFIX_TEST_SENTINEL][$HOME]"', cwd=ws.workspace, env=e)
        assert r.stdout.strip() == f"[][{ws.home}]"


# ---------------------------------------------------------------- venv


@pytest.mark.skipif(shutil.which("python3.12") is None, reason="python3.12 not installed")
def test_create_venv_and_run_python(sb):
    with sb.workspace() as ws:
        r = sb.create_venv(ws, "3.12")
        assert r.exit_code == 0, r.stderr
        assert (ws.venv / "bin" / "python").exists()
        r2 = sb.run('python -c "import sys; print(sys.prefix)"', cwd=ws.workspace, env=sb.env(ws))
        assert r2.exit_code == 0, r2.stderr
        assert Path(r2.stdout.strip()).resolve() == ws.venv.resolve()


def test_create_venv_unknown_version(sb):
    with sb.workspace() as ws:
        r = sb.create_venv(ws, "2.9.99")
        assert r.exit_code == 127
        assert "not found" in r.stderr
        r = sb.create_venv(ws, "/no/such/python")
        assert r.exit_code == 127


# ---------------------------------------------------------------- git helpers


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
         "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=env,
    ).stdout


@pytest.fixture
def repo(tmp_path) -> tuple[Path, str, str]:
    r = tmp_path / "src"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    (r / "pkg").mkdir()
    (r / "pkg" / "mod.py").write_text("x = 1\n")
    (r / "old.py").write_text("gone soon\n")
    (r / "bin.dat").write_bytes(b"\x00\x01\xff")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "one")
    c1 = _git(r, "rev-parse", "HEAD").strip()
    (r / "pkg" / "mod.py").write_text("x = 2\n")
    (r / "tests").mkdir()
    (r / "tests" / "test_new.py").write_text("def test(): pass\n")
    (r / "bin.dat").write_bytes(b"\xff\x00\x02\x03")
    (r / "old.py").unlink()
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "two")
    _git(r, "tag", "v1")
    c2 = _git(r, "rev-parse", "HEAD").strip()
    return r, c1, c2


def test_export_tree(repo, tmp_path):
    r, c1, _ = repo
    dest = tmp_path / "out"
    export_tree(r, c1, dest)
    assert not (dest / ".git").exists()
    assert (dest / "pkg" / "mod.py").read_text() == "x = 1\n"
    assert (dest / "old.py").exists()
    assert not (dest / "tests").exists()


def test_export_tree_bad_commit_raises(repo, tmp_path):
    r, _, _ = repo
    with pytest.raises(RuntimeError):
        export_tree(r, "deadbeef" * 5, tmp_path / "out")


def test_overlay_files(repo, tmp_path):
    r, c1, c2 = repo
    dest = tmp_path / "out"
    export_tree(r, c1, dest)
    overlay_files(r, c2, ["pkg/mod.py", "tests/test_new.py", "old.py", "bin.dat", "never.py"], dest)
    assert (dest / "pkg" / "mod.py").read_text() == "x = 2\n"
    assert (dest / "tests" / "test_new.py").read_text() == "def test(): pass\n"
    assert not (dest / "old.py").exists()
    assert (dest / "bin.dat").read_bytes() == b"\xff\x00\x02\x03"
    assert not (dest / "never.py").exists()


def test_overlay_rejects_escaping_paths(repo, tmp_path):
    r, _, c2 = repo
    dest = tmp_path / "out"
    dest.mkdir()
    for bad in ["../evil.py", "/etc/passwd", "a/../../evil.py"]:
        with pytest.raises(ValueError):
            overlay_files(r, c2, [bad], dest)
    # parent directory symlinked outside dest
    outside = tmp_path / "outside"
    outside.mkdir()
    (dest / "pkg").symlink_to(outside)
    with pytest.raises(ValueError):
        overlay_files(r, c2, ["pkg/mod.py"], dest)
    assert not (outside / "mod.py").exists()


def test_init_single_commit(repo, tmp_path, monkeypatch):
    r, c1, c2 = repo
    # A hostile global git config: a hooks path with a pre-commit/post-commit
    # hook that would leave a marker. init_single_commit must ignore it.
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    marker = tmp_path / "hook-ran"
    for name in ("pre-commit", "post-commit", "commit-msg"):
        h = hooks / name
        h.write_text(f"#!/bin/sh\ntouch {marker}\n")
        h.chmod(h.stat().st_mode | stat.S_IXUSR)
    gcfg = tmp_path / "gitconfig"
    gcfg.write_text(f"[core]\n\thooksPath = {hooks}\n[commit]\n\tgpgsign = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gcfg))
    monkeypatch.setenv("GIT_DIR", str(r / ".git"))  # must not leak in either

    dest = tmp_path / "out"
    export_tree(r, c2, dest)
    (dest / "pkg" / "__pycache__").mkdir()
    (dest / "pkg" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"x")
    init_single_commit(dest)
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL")

    assert not marker.exists()
    assert _git(dest, "rev-list", "--all", "--count").strip() == "1"
    assert _git(dest, "remote").strip() == ""
    assert _git(dest, "tag").strip() == ""
    assert _git(dest, "log", "-1", "--format=%an <%ae>|%s").strip() == "hindfix <hindfix@localhost>|base"
    assert _git(dest, "status", "--porcelain").strip() == ""
    files = _git(dest, "ls-files").split()
    assert "pkg/mod.py" in files and not any("__pycache__" in f for f in files)
    # the source repo is untouched
    assert _git(r, "rev-parse", "HEAD").strip() == c2


def test_init_single_commit_empty_tree(tmp_path):
    dest = tmp_path / "empty"
    dest.mkdir()
    init_single_commit(dest)
    assert _git(dest, "rev-list", "--all", "--count").strip() == "1"


def test_sweep_removes_only_dead_owners(tmp_path, monkeypatch):
    import subprocess
    import tempfile as _tf
    from hindfix.sandbox import OWNER_FILE, sweep_stale_workspaces

    monkeypatch.setattr(_tf, "tempdir", str(tmp_path))
    dead = subprocess.Popen(["true"]); dead.wait()
    live, gone, legacy = tmp_path / "hindfix-ws-live", tmp_path / "hindfix-ws-gone", tmp_path / "hindfix-ws-old"
    for d in (live, gone, legacy):
        d.mkdir()
    (live / OWNER_FILE).write_text(str(os.getpid()))
    (gone / OWNER_FILE).write_text(str(dead.pid))
    os.utime(legacy, (0, 0))  # no owner file and ancient
    removed = sweep_stale_workspaces()
    assert sorted(p.name for p in removed) == ["hindfix-ws-gone", "hindfix-ws-old"]
    assert live.exists() and not gone.exists() and not legacy.exists()


def test_write_fresh_and_read_untrusted_never_follow_links(tmp_path):
    from hindfix.sandbox import read_untrusted, write_fresh

    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    d = tmp_path / "task"
    d.mkdir()
    link = d / "model.patch"
    link.symlink_to(outside)

    assert read_untrusted(link) is None  # a link is not read
    write_fresh(link, b"patch")  # the link is replaced, not written through
    assert outside.read_text() == "keep me"
    assert not link.is_symlink() and link.read_bytes() == b"patch"
    assert read_untrusted(link) == b"patch"
    assert read_untrusted(d) is None and read_untrusted(d / "missing") is None
    assert read_untrusted(link, max_bytes=2) is None  # oversized


def test_parse_junit_ignores_a_link(tmp_path):
    from hindfix.validate import parse_junit

    real = tmp_path / "real.xml"
    real.write_text('<testsuite><testcase classname="t" name="a"/></testsuite>')
    assert parse_junit(real) == {"t::a": "passed"}
    link = tmp_path / "junit.xml"
    link.symlink_to(real)
    assert parse_junit(link) == {}


def test_rmtree_does_not_chmod_link_targets(tmp_path):
    from hindfix.sandbox import _force_rmtree

    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    outside.chmod(0o400)
    root = tmp_path / "ws"
    (root / "locked").mkdir(parents=True)
    (root / "locked" / "link").symlink_to(outside)
    (root / "locked").chmod(0o500)  # removal fails first, the error handler steps in
    _force_rmtree(root)
    assert not root.exists()
    assert outside.read_text() == "x" and (outside.stat().st_mode & 0o777) == 0o400


def test_sweep_spares_processes_hindfix_did_not_start(tmp_path, monkeypatch):
    """A stale workspace is removed, but only processes started through a
    hindfix sandbox are killed: not a shell someone left open in the folder."""
    import signal
    import subprocess
    import sys
    import tempfile as _tf
    from hindfix.sandbox import OWNER_FILE, sweep_stale_workspaces

    monkeypatch.setattr(_tf, "tempdir", str(tmp_path))
    dead = subprocess.Popen(["true"]); dead.wait()
    stale = tmp_path / "hindfix-ws-stale"
    stale.mkdir()
    (stale / OWNER_FILE).write_text(str(dead.pid))
    code = "import time; time.sleep(120)"
    base_env = {"PATH": os.environ["PATH"]}
    bystander = subprocess.Popen([sys.executable, "-c", code], cwd=stale, env=base_env)
    leftover = subprocess.Popen([sys.executable, "-c", code], cwd=stale, env={**base_env, "HINDFIX_WS_TOKEN": "abc"})
    try:
        time.sleep(0.5)
        assert sweep_stale_workspaces() == [stale]
        assert not stale.exists()
        assert leftover.wait(timeout=10) == -signal.SIGKILL
        assert bystander.poll() is None  # still running
    finally:
        for p in (bystander, leftover):
            p.kill()
            p.wait()


def test_overlay_replaces_a_link_without_writing_through_it(toy_repo, tmp_path):
    """Restoring a test file over a symlink replaces the link; the file it
    pointed at is untouched."""
    from hindfix.sandbox import export_tree, overlay_files

    dest = tmp_path / "dest"
    export_tree(toy_repo, "HEAD", dest)
    outside = tmp_path / "outside.py"
    outside.write_text("keep me\n")
    target = dest / "tests" / "test_core.py"
    expected = subprocess.run(["git", "-C", str(toy_repo), "show", "HEAD:tests/test_core.py"],
                              capture_output=True, check=True).stdout
    target.unlink()
    target.symlink_to(outside)

    overlay_files(toy_repo, "HEAD", ["tests/test_core.py"], dest)

    assert outside.read_text() == "keep me\n"
    assert not target.is_symlink() and target.read_bytes() == expected


def test_init_single_commit_is_stable_under_repetition(toy_repo, tmp_path):
    """Smoke test: copying .git right after the commit must not race git's
    background maintenance. The race (maintenance.lock vanishing mid-copy)
    showed up only under load, in the full suite; this does not reproduce it
    reliably on its own."""
    from hindfix.sandbox import export_tree, host_git, init_single_commit, trusted_git_dir

    for i in range(25):
        dest = tmp_path / f"ws{i}" / "workspace"
        export_tree(toy_repo, "HEAD", dest)
        init_single_commit(dest)
        assert trusted_git_dir(dest).is_dir()
        assert host_git(dest, "rev-list", "--count", "HEAD").stdout.strip() == b"1"


# ---------------------------------------------------------------- disk limit (config + size count)


def test_disk_limit_config_parsing():
    from hindfix.models import SandboxConfig, parse_size

    assert parse_size("8g") == 8 << 30
    assert parse_size("512M") == 512 << 20
    assert parse_size("1.5GiB") == int(1.5 * (1 << 30))
    assert parse_size("none") is None and parse_size("") is None
    assert SandboxConfig().disk_limit == "8g"
    for bad, msg in (("4x", "not a size"), ("4", "no unit"), (4, "no unit"), ("1m", "too small"),
                     (True, "expected a size"), ("-1g", "not a size")):
        with pytest.raises(ValueError, match=msg) as e:
            SandboxConfig(disk_limit=bad)
        assert "[sandbox] disk_limit" in str(e.value)


def test_disk_limit_in_hindfix_toml(tmp_path):
    from hindfix.models import load_config

    p = tmp_path / "hindfix.toml"
    p.write_text('[sandbox]\ndisk_limit = "2g"\n')
    assert load_config(p).sandbox.disk_limit == "2g"
    p.write_text('[sandbox]\ndisk_limit = "lots"\n')
    with pytest.raises(ValueError, match="disk_limit"):
        load_config(p)


def test_tree_usage_counts_hidden_and_linked_files_once(tmp_path):
    from hindfix.sandbox import tree_usage

    (tmp_path / "a").write_bytes(os.urandom(1 << 20))
    os.link(tmp_path / "a", tmp_path / "a-link")  # same blocks: counted once
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "b").write_bytes(os.urandom(1 << 20))
    hidden.chmod(0)  # unreadable: still counted, and its mode is put back
    try:
        used = tree_usage(tmp_path)
        assert 2 << 20 <= used < 3 << 20
        assert stat.S_IMODE(hidden.stat().st_mode) == 0
        assert tree_usage(tmp_path, stop_after=100) < used  # stops early once over
    finally:
        hidden.chmod(0o755)
