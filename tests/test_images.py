"""Docker image builds. Skipped when no docker daemon is reachable."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from hindfix import images

pytestmark = pytest.mark.skipif(not images.docker_available(), reason="docker not available")

PY = f"{sys.version_info.major}.{sys.version_info.minor}"
# Colima only shares the user's home with containers, so bind mounts live here.
WS_ROOT = Path.home() / ".cache" / "hindfix" / "ws"


def _run(tag: str, *cmd: str, mount: Path | None = None) -> subprocess.CompletedProcess:
    args = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "-e", "HOME=/home/hindfix"]
    if mount is not None:
        args += ["-v", f"{mount}:/home/hindfix"]
    return subprocess.run(args + [tag, *cmd], capture_output=True, text=True, timeout=300)


def _rmi(tag: str) -> None:
    subprocess.run(["docker", "image", "rm", "-f", tag], capture_output=True)
    images._ready.discard(tag)


@pytest.fixture
def mount_dir():
    d = WS_ROOT / f"test-images-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_base_image_builds_and_is_reused():
    tag = images.base_image(PY)
    assert tag.startswith(f"hindfix-base:py{PY}-")
    images._ready.discard(tag)  # force the docker image inspect path
    t0 = time.monotonic()
    assert images.base_image(PY) == tag
    assert time.monotonic() - t0 < 15


def test_base_image_rejects_bad_version():
    with pytest.raises(ValueError):
        images.base_image("3.12; rm -rf /")


def test_base_image_tools_and_host_uid(mount_dir: Path):
    tag = images.base_image(PY)
    r = _run(tag, "sh", "-c",
             f"id -u; id -g; git --version; python{PY} --version; echo $PIP_DISABLE_PIP_VERSION_CHECK;"
             " stat -c %a /home/hindfix; ps -p 1 >/dev/null && echo ps-ok")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split("\n")
    assert lines[0] == str(os.getuid()) and lines[1] == str(os.getgid())
    assert lines[2].startswith("git version")
    assert lines[3].startswith(f"Python {PY}")
    assert lines[4] == "1"
    assert lines[5] == "1777"
    assert lines[6] == "ps-ok"

    r = _run(tag, "sh", "-c",
             f"python{PY} -m venv /home/hindfix/venv && /home/hindfix/venv/bin/python -c 'print(42)'",
             mount=mount_dir)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "42"
    cfg = mount_dir / "venv" / "pyvenv.cfg"
    assert cfg.exists() and cfg.stat().st_uid == os.getuid()


def test_agent_image_empty_setup_is_base():
    assert images.agent_image(PY, []) == images.base_image(PY)


def test_agent_image_bakes_setup_and_is_reused():
    setup = [f"echo ok > /opt/marker && chmod a+r /opt/marker  # {uuid.uuid4().hex}"]
    tag = images.agent_image(PY, setup)
    try:
        assert tag.startswith("hindfix-agent:")
        r = _run(tag, "cat", "/opt/marker")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "ok"
        images._ready.discard(tag)
        t0 = time.monotonic()
        assert images.agent_image(PY, setup) == tag
        assert time.monotonic() - t0 < 15
        other = images.agent_image(PY, setup + ["true"])
        _rmi(other)
        assert other != tag  # different setup, different tag
    finally:
        _rmi(tag)


def test_agent_image_failing_setup_raises():
    marker = f"hindfix-test-{uuid.uuid4().hex[:8]}"
    with pytest.raises(RuntimeError) as ei:
        images.agent_image(PY, [f"echo {marker}", "exit 7"])
    msg = str(ei.value)
    assert marker in msg
    assert "7" in msg


def test_node_base_dockerfile_shape():
    """JavaScript repos get a node:<v>-slim base with the same tools, plus corepack.
    (Text only: building it is covered when a JavaScript repo runs.)"""
    from hindfix.images import _base_dockerfile

    df = _base_dockerfile("3.12", node="22")
    assert df.startswith("FROM node:22-slim\n")
    assert "git ca-certificates curl procps" in df and "chmod 1777 /home/hindfix" in df
    assert "corepack enable" in df
    assert _base_dockerfile("3.12").startswith("FROM python:3.12-slim\n")
    with pytest.raises(ValueError):
        images.base_image("3.12", node="latest; rm -rf /")
