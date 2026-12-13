"""Shared data formats, config, state paths and small git helpers.

Every stage reads and writes the JSON files defined here, so stages can be
rerun independently.
"""
from __future__ import annotations

import datetime
import fnmatch
import json
import math
import os
import re
import stat
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path, PurePosixPath
from typing import Any

# ---------------------------------------------------------------- state paths

STATE_DIR = Path(".hindfix")  # default; HINDFIX_STATE_DIR overrides it
STATE_DIR_ENV = "HINDFIX_STATE_DIR"


def state_dir() -> Path:
    """Where all state lives. Read at call time so the env var can change between calls;
    a relative value is relative to the current directory."""
    value = os.environ.get(STATE_DIR_ENV)
    return Path(value) if value else STATE_DIR


def tasks_dir() -> Path:
    return state_dir() / "tasks"


def runs_dir() -> Path:
    return state_dir() / "runs"


def meta_path() -> Path:
    """Repo-level metadata written by `mine`: see RepoMeta."""
    return state_dir() / "meta.json"


def validation_logs_dir() -> Path:
    return state_dir() / "validation"


from .netproxy import (ANTHROPIC_ENDPOINTS, DEFAULT_AGENT_HOSTS, DEFAULT_INJECT_HOSTS,  # noqa: E402 - shared with the sandbox
                       DEFAULT_INSTALL_HOSTS, parse_endpoints)

# ---------------------------------------------------------------- language profiles
#
# Everything language-specific lives in a LanguageProfile. The pipeline asks
# the profile which files are tests or source, how to set up the environment
# and what the default install/test commands are. Scoring is language-neutral
# (JUnit XML). Add a language by adding a profile to PROFILES.


@dataclass(frozen=True)
class LanguageProfile:
    name: str
    source_exts: tuple[str, ...]  # a "source change" touches one of these
    test_dirs: tuple[str, ...]  # any file under one of these dirs is a test file
    test_globs: tuple[str, ...]  # fnmatch patterns on the file name
    support_files: tuple[str, ...]  # test-side files that are not run directly
    env_setup: str  # "venv" (python venv per workspace) or "none"
    install: str  # default install command
    test: str  # default test command; {junit} and {files} are filled in
    # File-name globs a model patch may not change: they control how tests run
    # (a planted one can force every test to pass). Dropped from the patch.
    harness_globs: tuple[str, ...] = ()
    # File-name globs a model patch may change but that are flagged in results
    # (packaging/build config can run code at install time).
    config_globs: tuple[str, ...] = ()
    # Directories the install step fills inside the workspace (node_modules).
    # Never taken from a model patch, and not part of the install-time
    # integrity check: dependencies ship their own test files.
    dependency_dirs: tuple[str, ...] = ()
    # How the agent prompt names the language ("You are in a <display> repository")
    display: str = ""

    def is_dependency_path(self, path: str) -> bool:
        return any(p in self.dependency_dirs for p in Path(path).parts)

    def _matches(self, path: str, globs: tuple[str, ...]) -> bool:
        return any(fnmatch.fnmatch(Path(path).name, g) for g in globs)

    def is_protected_file(self, path: str) -> bool:
        """Never taken from a model patch: test files and test-harness config."""
        return self.is_test_file(path) or self._matches(path, self.harness_globs)

    def is_config_file(self, path: str) -> bool:
        return self._matches(path, self.config_globs)

    def is_test_file(self, path: str) -> bool:
        parts = Path(path).parts
        if not parts:
            return False
        if any(p in self.test_dirs for p in parts[:-1]):
            return True
        name = parts[-1]
        return name in self.support_files or any(fnmatch.fnmatch(name, g) for g in self.test_globs)

    def is_source_file(self, path: str) -> bool:
        return path.endswith(self.source_exts) and not self.is_test_file(path)

    def is_runnable_test_file(self, path: str) -> bool:
        """Test files we pass to the runner: source-language files that are
        not support files (conftest.py, setup files)."""
        return path.endswith(self.source_exts) and Path(path).name not in self.support_files


PYTHON = LanguageProfile(
    name="python",
    display="Python",
    source_exts=(".py",),
    test_dirs=("tests", "test"),
    test_globs=("test_*.py", "*_test.py"),
    support_files=("conftest.py",),
    env_setup="venv",
    install="pip install -e . && pip install pytest",
    test="python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}",
    harness_globs=("conftest.py", "pytest.ini", "tox.ini", ".pytest.ini", "sitecustomize.py",
                   "usercustomize.py", "*.pth"),
    config_globs=("setup.py", "setup.cfg", "pyproject.toml", "requirements*.txt", "MANIFEST.in"),
)

# Defined so the shape is proven; not exercised end to end yet.
JAVASCRIPT = LanguageProfile(
    name="javascript",
    display="JavaScript/TypeScript",
    source_exts=(".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"),
    test_dirs=("test", "tests", "__tests__"),
    test_globs=("*.test.*", "*.spec.*"),
    support_files=("setupTests.js", "setupTests.ts", "vitest.setup.ts", "jest.setup.js"),
    env_setup="none",
    install="npm ci",
    # needs jest-junit; for vitest use: npx vitest run --reporter=junit --outputFile={junit} {files}
    test="JEST_JUNIT_OUTPUT_FILE={junit} npx jest --ci --reporters=default --reporters=jest-junit {files}",
    harness_globs=("jest.config.*", "vitest.config.*", "vitest.workspace.*", "babel.config.*", ".babelrc"),
    config_globs=("package.json", "package-lock.json", "tsconfig*.json", "pnpm-lock.yaml", "yarn.lock"),
    dependency_dirs=("node_modules",),
)

PROFILES: dict[str, LanguageProfile] = {p.name: p for p in (PYTHON, JAVASCRIPT)}


def get_profile(name: str) -> LanguageProfile:
    try:
        return PROFILES[name]
    except KeyError:
        raise ValueError(f"unknown language {name!r}; known: {', '.join(PROFILES)}") from None


# Module-level shortcuts, Python by default (spec rules).
def is_test_file(path: str, profile: LanguageProfile = PYTHON) -> bool:
    """Spec: under tests/ or test/, or named test_*.py, *_test.py, conftest.py."""
    return profile.is_test_file(path)


def is_runnable_test_file(path: str, profile: LanguageProfile = PYTHON) -> bool:
    return profile.is_runnable_test_file(path)


# ---------------------------------------------------------------- tasks

STATUS_CANDIDATE = "candidate"
STATUS_VALID = "valid"
STATUS_REJECTED = "rejected"

REJECT_INSTALL_FAILED = "install_failed"
REJECT_NO_FAILING_TEST = "no_failing_test"
REJECT_FLAKY = "flaky"
REJECT_TIMEOUT = "timeout"
REJECT_HARNESS_ERROR = "harness_error"  # git/tree problem, e.g. a submodule test path
REJECT_DISK_LIMIT = "disk_limit"  # the workspace reached [sandbox] disk_limit (docker backend)


@dataclass
class Task:
    task_id: str
    repo: str
    base_commit: str
    fix_commit: str
    fix_date: str  # ISO 8601 committer date of the fix commit
    statement: str  # the fix commit's message, kept as mined
    # Where the text agents see comes from (set by `hindfix describe`):
    # "commit" (the commit message), "issue+rewrite" (the linked GitHub issue,
    # rewritten as a symptoms-only report), "rewrite" (the commit rewritten that
    # way) or "issue" (raw issue text, only with `describe --no-rewrite`).
    statement_source: str = "commit"
    prompt_statement: str | None = None  # what the agent sees; None = the cleaned commit message
    statement_ref: str | None = None  # e.g. "owner/repo#123" for an issue
    commit_hint: str | None = None  # how much the commit message gives the fix away: none | some | solution
    issue_hint: str | None = None  # the same rating for the linked issue's text
    gold_patch: str = ""
    test_files: list[str] = field(default_factory=list)
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    status: str = STATUS_CANDIDATE
    reject_reason: str | None = None
    # Set by `hindfix strength`: how many broken variants of the fix the
    # fail_to_pass tests reject, e.g. {"caught": 9, "total": 10, "missed": [...]}.
    # None until measured (and for task files written before it existed).
    test_strength: dict[str, Any] | None = None

    def path(self) -> Path:
        return tasks_dir() / f"{self.task_id}.json"

    def save(self) -> Path:
        p = self.path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(self), indent=2) + "\n")
        return p

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Task":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})

    @classmethod
    def load(cls, path: Path) -> "Task":
        return cls.from_dict(json.loads(path.read_text()))


TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*: .+$")


SQUASH_SEPARATOR_RE = re.compile(r"^-{3,}$")


def clean_statement(statement: str) -> str:
    """The statement as shown to agents: the commit message without its
    trailing git trailer block (Claude-Session:, Co-Authored-By:,
    Signed-off-by:, ...) and without GitHub's squash-merge separator line
    ("---------") left at the end. Trailers are metadata, and can carry
    private links."""
    text = _strip_trailers(statement)
    lines = text.splitlines()
    if len(lines) > 1 and SQUASH_SEPARATOR_RE.match(lines[-1].strip()):
        text = _strip_trailers("\n".join(lines[:-1]))
    return text


def _strip_trailers(statement: str) -> str:
    lines = statement.strip().splitlines()
    end = len(lines)
    while end > 1 and TRAILER_RE.match(lines[end - 1].strip()):
        end -= 1
    if end < len(lines) and end > 1 and lines[end - 1].strip() == "":
        return "\n".join(lines[:end]).strip()
    return statement.strip()


def agent_statement(task: Task) -> str:
    """The bug report as shown to agents: prompt_statement when `describe` set
    one, else the commit message without its trailers."""
    prompt = getattr(task, "prompt_statement", None)
    if prompt and prompt.strip():
        return prompt.strip()
    return clean_statement(task.statement)


def load_tasks(status: str | None = None) -> list[Task]:
    """All tasks, newest fix first, optionally filtered by status."""
    d = tasks_dir()
    if not d.exists():
        return []
    tasks = [Task.load(p) for p in d.glob("*.json")]
    if status:
        tasks = [t for t in tasks if t.status == status]
    tasks.sort(key=lambda t: t.fix_date, reverse=True)
    return tasks


def make_task_id(repo_name: str, sha: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", repo_name)
    return f"{safe}__{sha[:8]}"


# ---------------------------------------------------------------- repo meta


@dataclass
class RepoMeta:
    repo: str  # name, e.g. "more-itertools"
    source: str  # path or URL given to `mine`
    path: str  # absolute path of the local git checkout used by all stages
    branch: str
    newest_commit: str
    oldest_commit: str  # oldest commit walked
    commits_scanned: int
    candidates: int

    def save(self) -> None:
        meta_path().parent.mkdir(parents=True, exist_ok=True)
        meta_path().write_text(json.dumps(asdict(self), indent=2) + "\n")

    @classmethod
    def load(cls) -> "RepoMeta":
        if not meta_path().exists():
            raise FileNotFoundError("No .hindfix/meta.json: run `hindfix mine <repo>` first.")
        return cls(**json.loads(meta_path().read_text()))


# ---------------------------------------------------------------- results


@dataclass
class Result:
    run_id: str
    task_id: str
    agent: str
    resolved: bool = False
    f2p_passed: int = 0
    f2p_total: int = 0
    p2p_passed: int = 0
    p2p_total: int = 0
    model_patch: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    exit_code: int | None = 0
    cost_usd: float | None = None
    tokens: int | None = None
    error: str | None = None
    # extra (not in the spec's minimum, harmless to readers)
    turns: int | None = None
    # token breakdown, when the agent reports one (optional: older results have
    # only `tokens`). tokens_in counts all input, cached reads included;
    # tokens_cached is the cached-read part of it; tokens_out all output,
    # reasoning included. The report prices them with the agent's `price`.
    tokens_in: int | None = None
    tokens_cached: int | None = None
    tokens_out: int | None = None
    # integrity notes, e.g. "excluded:conftest.py", "touched:pyproject.toml", "reaped:2"
    flags: list[str] = field(default_factory=list)
    log_path: str | None = None
    patch_path: str | None = None
    sandbox: str = "local"  # backend the agent ran under: local | docker
    # container runtime on the docker backend: "default" (Docker's) or "gvisor";
    # results written before this field existed read as "default"
    runtime: str = "default"

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Result":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


# Run directory layout (written by evaluate, read by report):
#   .hindfix/runs/<run_id>/results.jsonl          one Result per line
#   .hindfix/runs/<run_id>/patches/<task_id>__<agent>.diff
#   .hindfix/runs/<run_id>/logs/<task_id>__<agent>.log      agent stdout+stderr
#   .hindfix/runs/<run_id>/logs/<task_id>__<agent>.eval.log evaluation output
# run_id = UTC timestamp "YYYYmmddTHHMMSSZ", so runs sort chronologically.
# Result.patch_path / log_path are relative to the run directory.


def run_artifact_name(task_id: str, agent: str) -> str:
    return f"{task_id}__{agent}"


def load_results(run_dir: Path) -> list[Result]:
    p = run_dir / "results.jsonl"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(errors="replace").splitlines():
        try:
            out.append(Result.from_dict(json.loads(line)))
        except (ValueError, TypeError):
            continue  # blank or partial line (run killed mid-write)
    return out


# ---------------------------------------------------------------- config


@dataclass
class RepoConfig:
    language: str = "python"
    python: str = "3.12"  # interpreter for env_setup = "venv"
    node: str = "22"  # Node major version for JavaScript repos on the docker backend
    install: str = ""  # empty = the language profile's default
    test: str = ""  # empty = the language profile's default
    install_timeout_s: int = 600
    test_timeout_s: int = 600

    def __post_init__(self) -> None:
        prof = get_profile(self.language)  # fails fast on an unknown language
        self.install = self.install or prof.install
        self.test = self.test or prof.test

    @property
    def profile(self) -> LanguageProfile:
        return get_profile(self.language)


@dataclass
class AgentConfig:
    name: str
    cmd: str = ""
    setup: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)
    timeout_s: int = 900
    home: str = "temp"  # "temp" or "host" (local backend only; docker always uses a temp HOME)
    # Commands baked (as root) into the agent's image on the docker backend, before `setup`.
    # Ignored by the local backend, so one agent definition serves both.
    docker_setup: list[str] = field(default_factory=list)
    # The model's training cutoff, "YYYY-MM-DD". The report splits this agent's
    # score into fixes on or before it (possibly memorised) and fixes after it.
    cutoff: str | None = None
    # docker backend, network = "allowlist": the hosts this agent may reach while
    # it works. None = [sandbox] agent_hosts (the Anthropic API by default).
    allow_hosts: list[str] | None = None
    # also allow the package registries ([sandbox] install_hosts) while it works
    registries: bool = False
    # Credential injection (docker, network = "allowlist"): these env names reach
    # the agent as placeholders; the proxy holds the real values and swaps them
    # in on requests to inject_hosts, for inject_endpoints only. None = the
    # Anthropic credentials (INJECT_AUTO) that `env` passes through; [] = off.
    inject: list[str] | None = None
    inject_hosts: list[str] | None = None  # None = ["api.anthropic.com"]
    inject_endpoints: list[str] | None = None  # None = the Anthropic API's (netproxy.ANTHROPIC_ENDPOINTS)
    # USD per million tokens, {input, cached_input (default: input), output}.
    # The report estimates a cost from the token breakdown with it when the
    # agent reports none (at report time, so adding it later re-prices old runs).
    price: dict[str, float] | None = None
    # Files copied into the agent's temp HOME at the start of each task:
    # {path relative to HOME: file on this machine}, e.g. a subscription login
    # {".codex/auth.json": "~/.config/hindfix/codex/auth.json"}. Never baked
    # into an image or written into the workspace; discarded with the HOME.
    home_files: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.price = parse_price(self.price, self.name)
        self.home_files = parse_home_files(self.home_files, self.name)
        if self.home_files and self.home != "temp":
            raise ValueError(f'[agents.{self.name}] home_files needs home = "temp": they would be '
                             "written into your real HOME")
        self.cutoff = parse_cutoff(self.cutoff, self.name)
        self.allow_hosts = parse_hosts(self.allow_hosts, f"[agents.{self.name}] allow_hosts")
        if not isinstance(self.registries, bool):
            raise ValueError(f"[agents.{self.name}] registries must be true or false, got {self.registries!r}")
        where = f"[agents.{self.name}]"
        if self.inject is not None:
            if isinstance(self.inject, str) or not isinstance(self.inject, (list, tuple)) or not all(
                    isinstance(n, str) and ENV_NAME_RE.fullmatch(n) for n in self.inject):
                raise ValueError(f'{where} inject must be a list of environment variable names, '
                                 f'e.g. ["ANTHROPIC_API_KEY"]; got {self.inject!r}')
            fixed = {e.split("=", 1)[0] for e in self.env if "=" in e}
            if fixed & set(self.inject):
                raise ValueError(f"{where} inject: {sorted(fixed & set(self.inject))[0]} is set in env with a "
                                 "value; inject takes names whose value comes from your shell")
            self.inject = list(dict.fromkeys(self.inject))
        custom_hosts = self.inject_hosts is not None
        hosts = parse_hosts(self.inject_hosts, f"{where} inject_hosts")
        if hosts is not None and any(h.startswith(".") for h in hosts):
            raise ValueError(f"{where} inject_hosts: name each host exactly (no leading dot)")
        self.inject_hosts = list(DEFAULT_INJECT_HOSTS) if hosts is None else hosts
        if self.inject_endpoints is None:
            if custom_hosts and set(self.inject_hosts) - set(DEFAULT_INJECT_HOSTS) and self.injected_names:
                raise ValueError(f'{where} inject_hosts: list the endpoints the agent may use with the injected '
                                 'credential in inject_endpoints, e.g. ["POST /v1/chat/completions"]')
            self.inject_endpoints = list(ANTHROPIC_ENDPOINTS)
        else:
            if isinstance(self.inject_endpoints, str) or not isinstance(self.inject_endpoints, (list, tuple)):
                raise ValueError(f'{where} inject_endpoints must be a list such as ["POST /v1/messages"]')
            try:
                parse_endpoints(self.inject_endpoints)
            except ValueError as e:
                raise ValueError(f"{where} inject_endpoints: {e}") from None
            self.inject_endpoints = list(self.inject_endpoints)

    @property
    def injected_names(self) -> list[str]:
        """The env names whose real value the proxy holds instead of the agent."""
        if self.inject is not None:
            return list(self.inject)
        return [e for e in self.env if e in INJECT_AUTO]


PRICE_KEYS = ("input", "cached_input", "output")


def parse_price(value: Any, agent: str = "") -> dict[str, float] | None:
    """An agent's `price`: USD per million tokens, {input, output} and
    optionally cached_input (default: input). None stays None. Raises ValueError."""
    if value is None:
        return None
    where = f"[agents.{agent}] price"
    example = "e.g. { input = 1.00, cached_input = 0.05, output = 5.00 } (USD per million tokens)"
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a table, {example}; got {value!r}")
    unknown = sorted(set(value) - set(PRICE_KEYS))
    if unknown:
        raise ValueError(f"{where}: unknown key {unknown[0]!r}; known: {', '.join(PRICE_KEYS)}")
    out: dict[str, float] = {}
    for key, v in value.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
            raise ValueError(f"{where}: {key} must be a number of USD per million tokens, 0 or more; got {v!r}")
        out[key] = float(v)
    missing = [k for k in ("input", "output") if k not in out]
    if missing:
        raise ValueError(f"{where}: {missing[0]} is required, {example}")
    out.setdefault("cached_input", out["input"])
    return {k: out[k] for k in PRICE_KEYS}


HOME_FILE_MAX = 1 << 20  # a login file is small; anything bigger is a mistake


def parse_home_files(value: Any, agent: str = "") -> dict[str, str]:
    """An agent's `home_files`: {path relative to HOME: host file}. Paths are
    normalised ("a//b" -> "a/b") and must stay inside HOME; host paths are
    expanded (~). Whether the host files exist is checked when a run starts
    (read_home_files), not here. Raises ValueError."""
    where = f"[agents.{agent}] home_files"
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f'{where} must be a table such as {{ ".codex/auth.json" = "~/.config/hindfix/codex/auth.json" }}; '
                         f"got {value!r}")
    out: dict[str, str] = {}
    for rel, src in value.items():
        if not isinstance(rel, str) or not isinstance(src, str) or not src.strip():
            raise ValueError(f"{where}: {rel!r} = {src!r}: both must be non-empty strings")
        p = PurePosixPath(rel)
        if not rel.strip() or p.is_absolute() or rel.startswith("~") or "\\" in rel \
                or any(part in ("..", ".") for part in rel.split("/")) or not p.parts:
            raise ValueError(f"{where}: {rel!r} must be a path relative to the agent's HOME, "
                             'such as ".codex/auth.json" (no leading / or ~, no . or ..)')
        key = p.as_posix()
        if key in out:
            raise ValueError(f"{where}: {rel!r} is listed twice")
        out[key] = os.path.expanduser(src)
    for key in out:  # one entry can't be the parent directory of another
        if any(other.startswith(key + "/") for other in out):
            raise ValueError(f"{where}: {key!r} is a file, so it can't also be a directory of another entry")
    return out


def read_home_files(cfg: "AgentConfig") -> dict[str, bytes]:
    """The bytes of each of an agent's home_files, read from the host now.
    Raises ValueError naming the agent and file (missing, not a regular file,
    unreadable, over HOME_FILE_MAX) but never its content."""
    out: dict[str, bytes] = {}
    for rel, src in cfg.home_files.items():
        where = f"[agents.{cfg.name}] home_files {rel!r}: {src}"
        try:
            with open(src, "rb") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"{where} is not a regular file")
                if st.st_size > HOME_FILE_MAX:
                    raise ValueError(f"{where} is larger than {HOME_FILE_MAX // 1024} KiB")
                data = f.read(HOME_FILE_MAX + 1)
        except FileNotFoundError:
            raise ValueError(f"{where} does not exist") from None
        except IsADirectoryError:
            raise ValueError(f"{where} is not a regular file") from None
        except OSError as e:
            raise ValueError(f"{where} can't be read ({e.strerror or type(e).__name__})") from None
        if len(data) > HOME_FILE_MAX:
            raise ValueError(f"{where} is larger than {HOME_FILE_MAX // 1024} KiB")
        out[rel] = data
    return out


# Injected by default when an agent's env passes them through.
INJECT_AUTO = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


CUTOFF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_cutoff(value: Any, agent: str = "") -> str | None:
    """A training cutoff as "YYYY-MM-DD", or None. Accepts a TOML date
    (cutoff = 2026-03-01, unquoted) too. Raises ValueError otherwise."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value.isoformat()
    where = f"[agents.{agent}] " if agent else ""
    if isinstance(value, str) and CUTOFF_RE.match(value):
        try:
            datetime.date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise ValueError(f'{where}cutoff must be a date written "YYYY-MM-DD", e.g. "2026-03-01"; got {value!r}')


# [sandbox] runtime -> the `docker run --runtime` value (None: Docker's default)
RUNTIMES = {"default": None, "gvisor": "runsc"}


@dataclass
class SandboxConfig:
    """[sandbox] in hindfix.toml. backend: "docker" (default) or "local".
    allow_unsafe_local applies to local only; the rest to docker only."""

    backend: str = "docker"
    # The local backend runs agents as you, unconfined: they can read your files
    # (and .hindfix/tasks, which hold the real fixes). `run` refuses agents other
    # than the built-in oracle and noop there unless this is true (or --unsafe-local).
    allow_unsafe_local: bool = False
    # "allowlist": no route out except HTTPS to the current phase's hosts,
    # through a proxy (see sandbox.phase_hosts). "bridge": open network.
    # "none": no network at all.
    network: str = "allowlist"
    # Hosts the install step may reach (package registries).
    install_hosts: list[str] | None = None
    # Hosts an agent may reach while it works, unless it sets its own
    # [agents.<name>] allow_hosts. Tests never get any.
    agent_hosts: list[str] | None = None
    # Deprecated: the old single allowlist. Used for install_hosts and/or
    # agent_hosts where those are not set.
    allow_hosts: list[str] | None = None
    memory: str = "3g"
    cpus: float = 2.0
    pids_limit: int = 2048
    # Most disk one workspace (repo, venv or node_modules, caches, temp files)
    # may use, e.g. "8g" or "512m"; "none" turns the cap off.
    disk_limit: str = "8g"
    # The Docker context (`docker context ls`) to run on, e.g. "colima-hindfix"
    # for a VM used by hindfix alone. None: the docker CLI's current context.
    # DOCKER_HOST or DOCKER_CONTEXT in the environment take precedence.
    docker_context: str | None = None
    # Container runtime for the sandbox containers: "default" (Docker's, runc)
    # or "gvisor" (runsc, a user-space kernel between the container and the
    # VM's kernel; it must be installed in the Docker VM).
    runtime: str = "default"

    def __post_init__(self) -> None:
        parse_size(self.disk_limit, "[sandbox] disk_limit")  # fails fast on a bad value
        if self.docker_context is not None and (
                not isinstance(self.docker_context, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}", self.docker_context)):
            raise ValueError(f"[sandbox] docker_context must be a Docker context name such as "
                             f'"colima-hindfix"; got {self.docker_context!r}')
        if self.runtime not in RUNTIMES:
            raise ValueError(f"[sandbox] runtime must be one of {', '.join(RUNTIMES)}; got {self.runtime!r}")
        legacy = parse_hosts(self.allow_hosts, "[sandbox] allow_hosts")
        install = parse_hosts(self.install_hosts, "[sandbox] install_hosts")
        agent = parse_hosts(self.agent_hosts, "[sandbox] agent_hosts")
        if legacy is not None and install is not None and agent is not None:
            raise ValueError("[sandbox] allow_hosts has no effect when install_hosts and agent_hosts are "
                             "both set; remove it")
        self.allow_hosts = legacy
        self.install_hosts = install if install is not None else (
            legacy if legacy is not None else list(DEFAULT_INSTALL_HOSTS))
        self.agent_hosts = agent if agent is not None else (
            legacy if legacy is not None else list(DEFAULT_AGENT_HOSTS))
        if not isinstance(self.allow_unsafe_local, bool):
            raise ValueError(f"[sandbox] allow_unsafe_local must be true or false, got {self.allow_unsafe_local!r}")


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"\.?{_LABEL}(?:\.{_LABEL})*")


def parse_hosts(value: Any, key: str) -> list[str] | None:
    """A network allowlist: a list of host names, each "api.example.com"
    (that name only) or ".example.com" (it and every subdomain). None stays
    None (not set); [] allows nothing. Raises ValueError, naming `key`."""
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f'{key} must be a list of host names, e.g. ["api.example.com"]; got {value!r}')
    out: list[str] = []
    for h in value:
        if not isinstance(h, str):
            raise ValueError(f"{key}: {h!r} is not a host name")
        name = h.strip().lower().rstrip(".")
        if "://" in name or "/" in name or ":" in name:
            raise ValueError(f'{key}: {h!r} must be a bare host name such as "api.example.com" '
                             "(no scheme, port or path: only HTTPS on port 443 is ever allowed)")
        if "*" in name:
            raise ValueError(f'{key}: {h!r}: wildcards are not supported; write ".example.com" '
                             "(a leading dot) to allow a domain and all its subdomains")
        if not _HOST_RE.fullmatch(name):
            raise ValueError(f"{key}: {h!r} is not a host name")
        if name.lstrip(".").replace(".", "").isdigit():
            raise ValueError(f"{key}: {h!r}: IP addresses are never allowed, use a host name")
        if name.startswith(".") and "." not in name[1:]:
            raise ValueError(f"{key}: {h!r} would allow a whole top-level domain")
        if name not in out:
            out.append(name)
    return out


_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?", re.IGNORECASE)
_SIZE_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}
MIN_DISK_LIMIT = 8 << 20  # the smallest disk image that holds a filesystem


def parse_size(value: Any, key: str = "size") -> int | None:
    """Bytes for a size like "8g", "512m" or "1.5G" (units are powers of 1024).
    "none", "off" or "" mean no limit (None). Raises ValueError, naming `key`."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f"{key}: expected a size such as \"8g\", got {value!r}")
    if isinstance(value, int):
        raise ValueError(f"{key}: {value} has no unit; write it as a string such as \"{value}g\" or \"{value}m\"")
    text = value.strip()
    if text.lower() in ("", "none", "off"):
        return None
    m = _SIZE_RE.fullmatch(text)
    if not m:
        raise ValueError(f"{key}: {value!r} is not a size; use a number and a unit, e.g. \"8g\" or \"512m\" "
                         "(or \"none\" for no limit)")
    if not m.group(2):
        raise ValueError(f"{key}: {value!r} has no unit; write e.g. \"{text}g\" or \"{text}m\"")
    n = int(float(m.group(1)) * _SIZE_UNITS[m.group(2).lower()])
    if n < MIN_DISK_LIMIT:
        raise ValueError(f"{key}: {value!r} is too small; the minimum is \"8m\"")
    return n


# Claude Code headless, on the host with your login: no tools, no session saved,
# no CLAUDE.md/plugins/hooks/MCP/user settings. The prompt arrives on stdin.
DEFAULT_DESCRIBE_CMD = (
    'claude -p --model claude-sonnet-5-5 --effort medium --tools "" '
    "--safe-mode --strict-mcp-config --setting-sources local "
    "--permission-prompts none --no-session-persistence --output-format text --max-budget-usd 0.5"
)


@dataclass
class DescribeConfig:
    """[describe] in hindfix.toml: the AI rewrite used by `hindfix describe`.
    cmd reads the prompt on stdin and prints the reply on stdout; it runs on
    the host, in an empty temp dir."""

    cmd: str = DEFAULT_DESCRIBE_CMD
    timeout_s: int = 180


@dataclass
class Config:
    repo: RepoConfig = field(default_factory=RepoConfig)
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    describe: DescribeConfig = field(default_factory=DescribeConfig)


def load_config(path: Path | None = None) -> Config:
    path = path or Path("hindfix.toml")
    if not path.exists():
        return Config()
    raw = tomllib.loads(path.read_text())
    repo_fields = {f.name for f in fields(RepoConfig)}
    repo = RepoConfig(**{k: v for k, v in raw.get("repo", {}).items() if k in repo_fields})
    agent_fields = {f.name for f in fields(AgentConfig)} - {"name"}
    for name, a in raw.get("agents", {}).items():
        unknown = sorted(set(a) - agent_fields) if isinstance(a, dict) else []
        if unknown:  # a misspelt inject key must not silently hand the agent its real key
            raise ValueError(f"unknown [agents.{name}] key {unknown[0]!r}; known: {', '.join(sorted(agent_fields))}")
    agents = {
        name: AgentConfig(name=name, **{k: v for k, v in a.items() if k in agent_fields})
        for name, a in raw.get("agents", {}).items()
    }
    sb_fields = {f.name for f in fields(SandboxConfig)}
    unknown = sorted(set(raw.get("sandbox", {})) - sb_fields)
    if unknown:  # a misspelt network key must not silently fall back to a default
        raise ValueError(f"unknown [sandbox] key {unknown[0]!r}; known: {', '.join(sorted(sb_fields))}")
    sandbox = SandboxConfig(**{k: v for k, v in raw.get("sandbox", {}).items() if k in sb_fields})
    d_fields = {f.name for f in fields(DescribeConfig)}
    describe = DescribeConfig(**{k: v for k, v in raw.get("describe", {}).items() if k in d_fields})
    return Config(repo=repo, agents=agents, sandbox=sandbox, describe=describe)


# ---------------------------------------------------------------- git (host side)


def git(repo: Path | str, *args: str, check: bool = True, timeout: float = 300) -> str:
    """Run git in `repo` on the host and return stdout. Raises on failure if check."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        errors="replace",  # non-UTF-8 diffs must not crash mining
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout
