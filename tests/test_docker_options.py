"""[sandbox] docker_context and runtime: config checks and context selection,
without a Docker daemon (a fake docker CLI stands in)."""
import os
import stat

import pytest

from hindfix.models import RUNTIMES, SandboxConfig
from hindfix.sandbox import DockerUnavailable, use_docker_context


def test_defaults():
    sc = SandboxConfig()
    assert sc.docker_context is None and sc.runtime == "default"
    assert RUNTIMES == {"default": None, "gvisor": "runsc"}


@pytest.mark.parametrize("bad", ["", "a b", "-x", "ctx;rm", "x" * 200, 3])
def test_bad_context_rejected(bad):
    with pytest.raises(ValueError, match="docker_context"):
        SandboxConfig(docker_context=bad)


@pytest.mark.parametrize("bad", ["runsc", "kata", "", None])
def test_bad_runtime_rejected(bad):
    with pytest.raises(ValueError, match="runtime"):
        SandboxConfig(runtime=bad)


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """A docker CLI that knows one context, "colima-hindfix"."""
    exe = tmp_path / "docker"
    exe.write_text('#!/bin/sh\n[ "$1 $2 $3" = "context inspect colima-hindfix" ] && exit 0\n'
                   'echo "context not found" >&2; exit 1\n')
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    # setenv first, so monkeypatch restores these at teardown even when they
    # were unset: use_docker_context writes os.environ directly, and a
    # DOCKER_CONTEXT left behind would point every later test's docker at a
    # context that may not exist
    for var in ("DOCKER_HOST", "DOCKER_CONTEXT"):
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)


def test_context_selected(fake_docker):
    use_docker_context("colima-hindfix")
    assert os.environ["DOCKER_CONTEXT"] == "colima-hindfix"


def test_missing_context_names_the_start_command(fake_docker):
    with pytest.raises(DockerUnavailable, match=r"colima start -p other"):
        use_docker_context("colima-other")
    assert "DOCKER_CONTEXT" not in os.environ


@pytest.mark.parametrize("var", ["DOCKER_HOST", "DOCKER_CONTEXT"])
def test_environment_wins(fake_docker, monkeypatch, var):
    monkeypatch.setenv(var, "unix:///elsewhere.sock" if var == "DOCKER_HOST" else "mine")
    use_docker_context("colima-missing")  # not even checked
    assert os.environ.get("DOCKER_CONTEXT") == (None if var == "DOCKER_HOST" else "mine")


def test_context_does_not_leak_into_later_tests():
    """Runs after the tests above (file order): none of them left a context set."""
    assert os.environ.get("DOCKER_CONTEXT") != "colima-hindfix"
