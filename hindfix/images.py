"""Docker images for sandboxed workspaces.

Two layers, both built locally with `docker build -t TAG -` (Dockerfile on
stdin, no build context) and reused when the tag already exists:

    hindfix-base:py<python>-<hash>   python:<python>-slim + git, curl, procps,
                                    ca-certificates; /home/hindfix (mode 1777)
    hindfix-base:node<node>-<hash>   the same on node:<node>-slim (JavaScript
                                    repos), with corepack enabled for pnpm/yarn
    hindfix-agent:<hash>             base + an agent's `setup` commands, run as
                                    root at build time

Tags carry a content hash of what went into them, so editing the Dockerfile
or an agent's setup list builds a fresh image instead of reusing a stale one.

Containers run as the host uid:gid (not root) with HOME=/home/hindfix bind
mounted, so whatever `setup` installs must land on PATH and be readable and
executable by an arbitrary non-root uid (install system-wide, not under $HOME).
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
from typing import Sequence

BUILD_TIMEOUT_S = 1800
_TAIL_LINES = 40

# Verified setup for `[agents.claude] setup = [...]` in hindfix.toml.
# Installs Claude Code from Anthropic's signed apt repository (stable channel),
# documented at https://code.claude.com/docs/en/setup#install-with-linux-package-managers.
# It puts a root-owned, world-executable native binary at /usr/bin/claude, so it
# works for any uid with any HOME. Package-manager installs never auto-update
# (they need root); still pass DISABLE_AUTOUPDATER=1 at runtime (hindfix.toml env)
# so nothing tries to write an update into the bind-mounted HOME.
# apt verifies the repository signature with the .asc key directly (signed-by),
# so gnupg is not needed. Checked: `claude --version` as --user 501:20 with
# HOME=/home/hindfix on linux/arm64 (python:3.12-slim, Debian trixie).
CLAUDE_SETUP: tuple[str, ...] = (
    "install -d -m 0755 /etc/apt/keyrings",
    "curl -fsSL https://downloads.claude.ai/keys/claude-code.asc -o /etc/apt/keyrings/claude-code.asc",
    'echo "deb [signed-by=/etc/apt/keyrings/claude-code.asc] '
    'https://downloads.claude.ai/claude-code/apt/stable stable main" '
    "> /etc/apt/sources.list.d/claude-code.list",
    "apt-get update && apt-get install -y --no-install-recommends claude-code "
    "&& rm -rf /var/lib/apt/lists/*",
    "claude --version",
)

_lock = threading.Lock()
_tag_locks: dict[str, threading.Lock] = {}
_ready: set[str] = set()


def docker_available() -> bool:
    """True if the docker CLI can reach a daemon within ~10 s."""
    try:
        r = subprocess.run(["docker", "info"], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:10]


_APT_BASE = (
    "RUN apt-get update \\\n"
    " && apt-get install -y --no-install-recommends git ca-certificates curl procps \\\n"
    " && rm -rf /var/lib/apt/lists/* \\\n"
    " && mkdir -p /home/hindfix && chmod 1777 /home/hindfix\n"
)


def _base_dockerfile(python: str, node: str | None = None) -> str:
    if node:
        # Debian-based like the python image, so agent setups that use apt still work.
        # corepack provides pnpm/yarn shims system-wide; it downloads the pinned
        # package manager on first use (needs the network).
        return (
            f"FROM node:{node}-slim\n"
            + _APT_BASE
            + "RUN corepack enable\n"
            "ENV COREPACK_ENABLE_DOWNLOAD_PROMPT=0 NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false\n"
        )
    return (
        f"FROM python:{python}-slim\n"
        + _APT_BASE
        + "ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1\n"
    )


def _agent_dockerfile(base: str, setup: Sequence[str]) -> str:
    # Exec form with a JSON-encoded script: commands may contain quotes or
    # newlines without breaking the Dockerfile. Runs as root at build time.
    script = "set -eo pipefail\n" + "\n".join(setup) + "\n"
    return f"FROM {base}\nRUN {json.dumps(['/bin/bash', '-c', script])}\n"


def _image_exists(tag: str) -> bool:
    r = subprocess.run(["docker", "image", "inspect", tag], capture_output=True, timeout=60)
    return r.returncode == 0


def _build(tag: str, dockerfile: str) -> None:
    try:
        r = subprocess.run(
            ["docker", "build", "-t", tag, "-"],
            input=dockerfile, capture_output=True, text=True, timeout=BUILD_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as e:
        out = (_text(e.stdout) + _text(e.stderr))
        raise RuntimeError(f"docker build of {tag} timed out after {BUILD_TIMEOUT_S}s:\n"
                           + _tail(out)) from None
    if r.returncode != 0:
        raise RuntimeError(f"docker build of {tag} failed (exit {r.returncode}):\n"
                           + _tail(r.stdout + r.stderr))


def _text(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b.decode(errors="replace") if isinstance(b, bytes) else b


def _tail(out: str) -> str:
    return "\n".join(out.rstrip().splitlines()[-_TAIL_LINES:])


def _ensure(tag: str, dockerfile: str) -> str:
    """Build tag from dockerfile unless it already exists. One build per tag
    at a time within this process."""
    with _lock:
        if tag in _ready:
            return tag
        tag_lock = _tag_locks.setdefault(tag, threading.Lock())
    with tag_lock:
        if tag not in _ready:
            if not _image_exists(tag):
                _build(tag, dockerfile)
            with _lock:
                _ready.add(tag)
    return tag


def base_image(python: str, node: str | None = None) -> str:
    """Ensure the workspace base image and return its tag: python (e.g. "3.12"),
    or Node (e.g. "22") when `node` is given (JavaScript repos)."""
    if node:
        node = node.strip()
        if not re.fullmatch(r"\d+(\.\d+){0,2}", node):
            raise ValueError(f"node version must look like 22, got {node!r}")
        dockerfile = _base_dockerfile(python, node)
        return _ensure(f"hindfix-base:node{node}-{_hash(dockerfile)}", dockerfile)
    python = python.strip()
    if not re.fullmatch(r"\d+(\.\d+){0,2}", python):
        raise ValueError(f"python version must look like 3.12, got {python!r}")
    dockerfile = _base_dockerfile(python)
    return _ensure(f"hindfix-base:py{python}-{_hash(dockerfile)}", dockerfile)


def agent_image(python: str, setup: Sequence[str], node: str | None = None) -> str:
    """Ensure an image with the agent's setup commands baked in (run as root
    at build time) on top of base_image(python); return its tag. With no
    setup commands this is just the base image."""
    base = base_image(python, node)
    setup = [c for c in setup if c.strip()]
    if not setup:
        return base
    tag = f"hindfix-agent:{_hash(base + chr(0) + chr(10).join(setup))}"
    return _ensure(tag, _agent_dockerfile(base, setup))
