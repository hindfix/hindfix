"""home_files: files (e.g. a subscription login) copied into the agent's temp
HOME at the start of each task. Fake credentials only: the content must reach
the agent's HOME and nowhere else (results, logs, patches)."""
from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

import pytest

from hindfix import models
from hindfix.evaluate import run_agents
from hindfix.mine import mine_repo
from hindfix.models import (HOME_FILE_MAX, AgentConfig, Config, RepoConfig, SandboxConfig, load_config,
                            read_home_files)
from hindfix.sandbox import write_home_files
from hindfix.validate import validate_tasks

FAKE_TOKEN = "hindfix-fake-credential-7f3a9c1e5b"


@pytest.mark.parametrize("rel", ["/etc/passwd", "../x", "a/../../x", ".codex/../../x", "~/x", "./x", "", "a\\b"])
def test_rejects_paths_outside_home(rel):
    with pytest.raises(ValueError, match=r"\[agents\.a\] home_files: .* must be a path relative to the agent's HOME"):
        AgentConfig(name="a", home_files={rel: "/tmp/x"})


def test_rejects_bad_shapes():
    with pytest.raises(ValueError, match="home_files must be a table"):
        AgentConfig(name="a", home_files=[".x"])
    with pytest.raises(ValueError, match="both must be non-empty strings"):
        AgentConfig(name="a", home_files={".x": 1})
    with pytest.raises(ValueError, match="listed twice"):
        AgentConfig(name="a", home_files={".x/a": "/1", ".x//a": "/2"})
    with pytest.raises(ValueError, match="can't also be a directory"):
        AgentConfig(name="a", home_files={".x": "/1", ".x/a": "/2"})
    with pytest.raises(ValueError, match='home_files needs home = "temp"'):
        AgentConfig(name="a", home="host", home_files={".x": "/1"})


def test_from_toml_expands_tilde(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[agents.codex]\ncmd = "x"\nhome_files = { ".codex//auth.json" = "~/.config/hindfix/codex/auth.json" }\n')
    a = load_config(p).agents["codex"]
    assert a.home_files == {".codex/auth.json": str(Path.home() / ".config/hindfix/codex/auth.json")}


def test_read_errors_name_the_file_not_the_content(tmp_path):
    secret = tmp_path / "auth.json"
    a = AgentConfig(name="a", home_files={".x/auth.json": str(secret)})
    with pytest.raises(ValueError, match=r"\[agents\.a\] home_files '.x/auth.json': .*auth.json does not exist"):
        read_home_files(a)
    secret.mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        read_home_files(a)
    secret.rmdir()
    secret.write_bytes(b"x" * (HOME_FILE_MAX + 1))
    with pytest.raises(ValueError, match="larger than 1024 KiB"):
        read_home_files(a)
    secret.write_text(FAKE_TOKEN)
    if os.geteuid() != 0:
        secret.chmod(0)
        with pytest.raises(ValueError, match="can't be read") as e:
            read_home_files(a)
        assert FAKE_TOKEN not in str(e.value)
        secret.chmod(0o600)
    assert read_home_files(a) == {".x/auth.json": FAKE_TOKEN.encode()}


def test_write_modes_and_symlinks(tmp_path):
    home, outside = tmp_path / "home", tmp_path / "outside"
    home.mkdir()
    outside.mkdir()
    # left by an earlier phase: a symlinked dir and a symlink at the file's own path
    (home / ".codex").symlink_to(outside)
    (home / ".cfg").mkdir()
    (home / ".cfg" / "f").symlink_to(outside / "f")
    write_home_files(home, {".codex/auth.json": b"A", ".cfg/f": b"B", "top": b"C"})
    assert list(outside.iterdir()) == []  # nothing written through a symlink
    for rel, data in ((".codex/auth.json", b"A"), (".cfg/f", b"B"), ("top", b"C")):
        p = home / rel
        st = os.lstat(p)
        assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == os.getuid()
        assert p.read_bytes() == data
    for d in (".codex", ".cfg"):
        st = os.lstat(home / d)
        assert stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o700


# ---------------------------------------------------------------- end to end (local backend)

# Checks the file's sha256 and modes in HOME and that it is nowhere in the
# workspace; prints only "ok".
CHECK = """python - <<'PY'
import hashlib, os, pathlib, stat, sys
home = pathlib.Path(os.environ["HOME"])
f = home / ".fake/login/auth.json"
mode = lambda p: stat.S_IMODE(os.lstat(p).st_mode)
assert f.is_file() and not f.is_symlink(), "missing"
assert mode(f) == 0o600 and mode(home / ".fake") == 0o700 and mode(home / ".fake/login") == 0o700, "mode"
assert os.lstat(f).st_uid == os.getuid(), "owner"
assert hashlib.sha256(f.read_bytes()).hexdigest() == "{sha}", "sha"
assert not any(f.read_bytes() in p.read_bytes() for p in pathlib.Path(".").rglob("*")
               if p.is_file() and ".git" not in p.parts), "in workspace"
print("ok")
PY"""


@pytest.fixture
def mined(toy_repo, workdir):
    mine_repo(str(toy_repo))
    validate_tasks(config=Config(sandbox=SandboxConfig(backend="local")))
    assert models.load_tasks(models.STATUS_VALID)
    return workdir


def _cfg(tmp_path: Path, src: Path) -> Config:
    cmd = CHECK.replace("{sha}", hashlib.sha256(src.read_bytes()).hexdigest() if src.exists() else "")
    agent = AgentConfig(name="login", cmd=cmd, timeout_s=60, home_files={".fake/login/auth.json": str(src)})
    return Config(repo=RepoConfig(), agents={"login": agent},
                  sandbox=SandboxConfig(backend="local", allow_unsafe_local=True))


def test_local_run_copies_file_and_leaks_it_nowhere(mined, tmp_path):
    src = tmp_path / "creds" / "auth.json"
    src.parent.mkdir()
    src.write_text('{"tokens": {"access_token": "%s"}}\n' % FAKE_TOKEN)
    src.chmod(0o644)
    run_dir = run_agents(["login"], config=_cfg(tmp_path, src))
    (r,) = models.load_results(run_dir)
    log = (run_dir / r.log_path).read_text()
    assert r.exit_code == 0 and r.error is None, log[-2000:]
    assert "\nok\n" in log and "home_files: .fake/login/auth.json copied into HOME" in log
    for p in run_dir.rglob("*"):  # results.jsonl, logs, patches
        if p.is_file():
            assert FAKE_TOKEN not in p.read_text(errors="replace"), p
    assert src.read_text().count(FAKE_TOKEN) == 1 and stat.S_IMODE(src.stat().st_mode) == 0o644  # host copy untouched


def test_missing_file_fails_before_the_run(mined, tmp_path):
    missing = tmp_path / "nope" / "auth.json"
    before = set(models.runs_dir().iterdir()) if models.runs_dir().exists() else set()
    with pytest.raises(ValueError, match="home_files '.fake/login/auth.json': .*does not exist"):
        run_agents(["login"], config=_cfg(tmp_path, missing))
    after = set(models.runs_dir().iterdir()) if models.runs_dir().exists() else set()
    assert after == before  # no run directory, no per-task failures
