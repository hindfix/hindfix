"""Shared data formats, config, state paths and small git helpers.

Every stage reads and writes the JSON files defined here, so stages can be
rerun independently.
"""
from __future__ import annotations

import json
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------- state paths

STATE_DIR = Path(".rewind")


def state_dir() -> Path:
    return STATE_DIR


def tasks_dir() -> Path:
    return STATE_DIR / "tasks"


def runs_dir() -> Path:
    return STATE_DIR / "runs"


def meta_path() -> Path:
    """Repo-level metadata written by `mine`: see RepoMeta."""
    return STATE_DIR / "meta.json"


def validation_logs_dir() -> Path:
    return STATE_DIR / "validation"


# ---------------------------------------------------------------- test files

TEST_DIRS = ("tests", "test")


def is_test_file(path: str) -> bool:
    """Spec: under tests/ or test/, or named test_*.py, *_test.py, conftest.py."""
    parts = Path(path).parts
    if any(p in TEST_DIRS for p in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    return (
        (name.startswith("test_") and name.endswith(".py"))
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def is_runnable_test_file(path: str) -> bool:
    """Test files we pass to pytest: python files that are not conftest.py."""
    return path.endswith(".py") and Path(path).name != "conftest.py"


# ---------------------------------------------------------------- tasks

STATUS_CANDIDATE = "candidate"
STATUS_VALID = "valid"
STATUS_REJECTED = "rejected"

REJECT_INSTALL_FAILED = "install_failed"
REJECT_NO_FAILING_TEST = "no_failing_test"
REJECT_FLAKY = "flaky"
REJECT_TIMEOUT = "timeout"


@dataclass
class Task:
    task_id: str
    repo: str
    base_commit: str
    fix_commit: str
    fix_date: str  # ISO 8601 committer date of the fix commit
    statement: str
    statement_source: str = "commit"
    gold_patch: str = ""
    test_files: list[str] = field(default_factory=list)
    fail_to_pass: list[str] = field(default_factory=list)
    pass_to_pass: list[str] = field(default_factory=list)
    status: str = STATUS_CANDIDATE
    reject_reason: str | None = None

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
            raise FileNotFoundError("No .rewind/meta.json: run `rewind mine <repo>` first.")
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
    log_path: str | None = None
    patch_path: str | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Result":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


def load_results(run_dir: Path) -> list[Result]:
    p = run_dir / "results.jsonl"
    if not p.exists():
        return []
    return [Result.from_dict(json.loads(line)) for line in p.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------- config


@dataclass
class RepoConfig:
    python: str = "3.12"
    install: str = "pip install -e . && pip install pytest"
    test: str = "python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}"
    install_timeout_s: int = 600
    test_timeout_s: int = 600


@dataclass
class AgentConfig:
    name: str
    cmd: str = ""
    setup: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)
    timeout_s: int = 900
    home: str = "temp"  # "temp" or "host"


@dataclass
class Config:
    repo: RepoConfig = field(default_factory=RepoConfig)
    agents: dict[str, AgentConfig] = field(default_factory=dict)


def load_config(path: Path | None = None) -> Config:
    path = path or Path("rewind.toml")
    if not path.exists():
        return Config()
    raw = tomllib.loads(path.read_text())
    repo_fields = {f.name for f in fields(RepoConfig)}
    repo = RepoConfig(**{k: v for k, v in raw.get("repo", {}).items() if k in repo_fields})
    agent_fields = {f.name for f in fields(AgentConfig)} - {"name"}
    agents = {
        name: AgentConfig(name=name, **{k: v for k, v in a.items() if k in agent_fields})
        for name, a in raw.get("agents", {}).items()
    }
    return Config(repo=repo, agents=agents)


# ---------------------------------------------------------------- git (host side)


def git(repo: Path | str, *args: str, check: bool = True, timeout: float = 300) -> str:
    """Run git in `repo` on the host and return stdout. Raises on failure if check."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout
