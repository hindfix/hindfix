"""mine: walk a repo's default branch and turn bug-fix commits into candidate tasks."""
from __future__ import annotations

import re
from pathlib import Path

from .models import (
    PYTHON,
    STATUS_CANDIDATE,
    LanguageProfile,
    RepoMeta,
    Task,
    git,
    load_config,
    make_task_id,
    state_dir,
)

FIX_RE = re.compile(
    r"\bfix(e[sd]|ing)?\b|\bbug|\bregression|closes #|resolves #|fixes #", re.IGNORECASE
)
MIN_MESSAGE_LEN = 40
MAX_SRC_FILES = 5
MAX_SRC_LINES = 200


# ---------------------------------------------------------------- repo resolution


def is_url(repo: str) -> bool:
    if repo.startswith(("http://", "https://", "git@", "ssh://", "git://", "file://")):
        return True
    return repo.endswith(".git") and not Path(repo).is_dir()


def repo_name(repo: str) -> str:
    name = repo.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return name[: -len(".git")] if name.endswith(".git") else name


def resolve_repo(repo: str) -> tuple[Path, str, str]:
    """Return (local checkout path, ref to walk, branch name)."""
    if is_url(repo):
        path = (state_dir() / "repo").resolve()
        if (path / ".git").exists():
            git(path, "fetch", "--prune", "origin")
            git(path, "remote", "set-head", "origin", "--auto", check=False)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            git(path.parent, "clone", "--quiet", repo, str(path), timeout=3600)
        ref = git(path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
        return path, ref, ref.split("/", 1)[1]
    path = Path(repo).resolve()
    if not path.is_dir():
        raise FileNotFoundError(f"not a directory: {repo}")
    branch = git(path, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
    if not branch:  # detached HEAD: prefer main, then master
        for cand in ("main", "master"):
            if git(path, "rev-parse", "--verify", "-q", cand, check=False).strip():
                branch = cand
                break
        else:
            branch = "HEAD"
    return path, branch, branch


# ---------------------------------------------------------------- candidate rules


def message_ok(message: str, keyword_filter: bool = True) -> bool:
    message = message.strip()
    if len(message) < MIN_MESSAGE_LEN:
        return False
    return not keyword_filter or bool(FIX_RE.search(message))


def changed_files(path: Path, parent: str, sha: str) -> dict[str, int]:
    """{file: added+deleted lines} between parent and sha (binary files count 0 lines)."""
    out = git(path, "diff", "--numstat", "-z", "--no-renames", parent, sha)
    files = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        added, deleted, name = entry.split("\t", 2)
        files[name] = (0 if added == "-" else int(added)) + (0 if deleted == "-" else int(deleted))
    return files


def split_files(files: dict[str, int], profile: LanguageProfile = PYTHON) -> tuple[list[str], list[str]] | None:
    """(test files, non-test files) if the diff qualifies, else None."""
    tests = sorted(f for f in files if profile.is_test_file(f))
    src = sorted(f for f in files if not profile.is_test_file(f))
    if not tests or not any(profile.is_source_file(f) for f in src):
        return None
    if len(src) > MAX_SRC_FILES or sum(files[f] for f in src) > MAX_SRC_LINES:
        return None
    return tests, src


# ---------------------------------------------------------------- main entry


def mine_repo(
    repo: str,
    max_commits: int = 500,
    since: str | None = None,
    keyword_filter: bool = True,
    profile: LanguageProfile | None = None,
) -> list[Task]:
    profile = profile or load_config().repo.profile
    path, ref, branch = resolve_repo(repo)
    name = repo_name(repo if is_url(repo) else str(path))

    args = ["rev-list", "--no-merges", "--first-parent", f"--max-count={max_commits}"]
    if since:
        args.append(f"--since={since}")
    shas = git(path, *args, ref).split()

    tasks: list[Task] = []
    for sha in shas:
        parents, date, subject, body = git(
            path, "log", "-1", "--format=%P%x00%cI%x00%s%x00%b", sha
        ).split("\0", 3)
        parents = parents.split()
        if len(parents) != 1:
            continue
        subject, body = subject.strip(), body.strip()
        statement = f"{subject}\n\n{body}" if body else subject
        if not message_ok(statement, keyword_filter):
            continue
        split = split_files(changed_files(path, parents[0], sha), profile)
        if split is None:
            continue
        test_files, src_files = split
        gold = git(path, "diff", "--binary", "--no-renames", parents[0], sha, "--", *src_files)
        task = Task(
            task_id=make_task_id(name, sha),
            repo=name,
            base_commit=parents[0],
            fix_commit=sha,
            fix_date=date.strip(),
            statement=statement,
            gold_patch=gold,
            test_files=test_files,
        )
        if task.path().exists():
            existing = Task.load(task.path())
            if existing.status != STATUS_CANDIDATE:
                tasks.append(existing)  # keep validation results from an earlier run
                continue
        task.save()
        tasks.append(task)

    RepoMeta(
        repo=name,
        source=repo,
        path=str(path),
        branch=branch,
        newest_commit=shas[0] if shas else "",
        oldest_commit=shas[-1] if shas else "",
        commits_scanned=len(shas),
        candidates=len(tasks),
    ).save()
    return tasks
