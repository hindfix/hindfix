import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from hindfix import mine
from hindfix.cli import app
from hindfix.models import RepoMeta, Task, git, is_test_file, make_task_id, meta_path


def test_mine_finds_exactly_the_fix_candidates(toy, workdir):
    path, shas = toy
    tasks = mine.mine_repo(str(path))

    assert {t.fix_commit for t in tasks} == {shas["real_fix"], shas["fake_fix"]}

    by_role = {role: t for t in tasks for role, sha in shas.items() if t.fix_commit == sha}
    expected_tests = {"real_fix": ["tests/test_core.py"], "fake_fix": ["tests/test_text.py"]}
    for role, task in by_role.items():
        assert task.base_commit == git(path, "rev-parse", f"{task.fix_commit}^").strip()
        assert task.task_id == make_task_id("toy", task.fix_commit)
        assert task.repo == "toy"
        assert task.gold_patch.startswith("diff --git")
        assert "tests/" not in task.gold_patch
        assert task.test_files == expected_tests[role]
        assert task.fix_date.startswith("2024-01-")
        assert task.status == "candidate"
        assert task.statement.startswith("Fix ")
        assert Task.load(task.path()) == task

    assert "x equals hi\n\nThe upper bound" in by_role["real_fix"].statement
    assert "toymath/core.py" in by_role["real_fix"].gold_patch

    meta = RepoMeta.load()
    assert meta.path == str(path.resolve())
    assert meta.branch == "main"
    assert meta.commits_scanned == 5
    assert meta.candidates == 2
    assert meta.newest_commit == shas["fake_fix"]
    assert meta.oldest_commit == shas["initial"]
    assert json.loads(meta_path().read_text())["repo"] == "toy"


def test_no_keyword_filter_still_needs_tests_and_source(toy, workdir):
    path, shas = toy
    tasks = mine.mine_repo(str(path), keyword_filter=False)
    # docs (README only) and refactor (no test change) remain excluded; initial is a root commit
    assert {t.fix_commit for t in tasks} == {shas["real_fix"], shas["fake_fix"]}


def test_no_keyword_filter_includes_non_fix_messages(tmp_path, workdir):
    repo = tmp_path / "r"
    run = lambda *a: subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
        check=True, capture_output=True,
    )
    repo.mkdir()
    run("init", "-q", "-b", "main")
    (repo / "m.py").write_text("x = 1\n")
    run("add", "-A"); run("commit", "-qm", "init")
    (repo / "m.py").write_text("x = 2\n")
    (repo / "test_m.py").write_text("def test_x(): pass\n")
    run("add", "-A"); run("commit", "-qm", "Change the value of x and add a test for it")

    assert mine.mine_repo(str(repo)) == []
    assert len(mine.mine_repo(str(repo), keyword_filter=False)) == 1


def test_max_commits_limits_walk(toy, workdir):
    path, shas = toy
    tasks = mine.mine_repo(str(path), max_commits=2)
    assert [t.fix_commit for t in tasks] == [shas["fake_fix"]]
    assert RepoMeta.load().commits_scanned == 2


def test_message_filter():
    assert mine.message_ok("Fix clamp returning lo when x equals hi, ok")
    assert not mine.message_ok("Fix clamp")  # too short
    assert not mine.message_ok("Improve the documentation of the clamp function")
    assert mine.message_ok("Improve the documentation of the clamp function", keyword_filter=False)
    assert not mine.message_ok("short", keyword_filter=False)
    for msg in ["Fixes a crash", "fixed the thing", "Fixing it", "bugfix in", "Regression in",
                "closes #12", "Resolves #3", "fixes #9"]:
        assert mine.FIX_RE.search(msg), msg
    for msg in ["prefix handling", "suffixes", "debug output", "fixture setup"]:
        assert not mine.FIX_RE.search(msg), msg


def test_split_files_limits():
    assert mine.split_files({"a.py": 3}) is None  # no test file
    assert mine.split_files({"tests/t.py": 3, "README.md": 1}) is None  # no source .py
    assert mine.split_files({"tests/t.py": 3, "a.py": 1, "README.md": 1}) == (
        ["tests/t.py"], ["README.md", "a.py"])
    assert mine.split_files({"tests/t.py": 1, "a.py": 201}) is None  # too many lines
    six = {f"m{i}.py": 1 for i in range(6)} | {"tests/t.py": 1}
    assert mine.split_files(six) is None  # too many files


def test_is_test_file():
    for p in ["tests/test_a.py", "test/helpers.py", "pkg/tests/data.json", "test_x.py",
              "pkg/x_test.py", "conftest.py", "src/conftest.py"]:
        assert is_test_file(p), p
    for p in ["pkg/core.py", "testing.py", "pkg/contest.py", "README.md", "latest/x.py"]:
        assert not is_test_file(p), p


def test_url_detection_and_names():
    assert mine.is_url("https://github.com/a/b.git")
    assert mine.is_url("git@github.com:a/b.git")
    assert mine.is_url("ssh://git@host/a/b")
    assert not mine.is_url("/some/local/path")
    assert mine.repo_name("https://github.com/a/more-itertools.git") == "more-itertools"
    assert mine.repo_name("git@github.com:a/b.git") == "b"
    assert mine.repo_name("https://github.com/a/b/") == "b"


def test_gold_patch_applies_on_base_tree(toy, workdir, tmp_path):
    path, shas = toy
    for task in mine.mine_repo(str(path)):
        base = tmp_path / f"base-{task.fix_commit[:8]}"
        base.mkdir()
        archive = subprocess.run(["git", "-C", str(path), "archive", task.base_commit],
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(base)], input=archive, check=True)
        patch = tmp_path / "gold.diff"
        patch.write_text(task.gold_patch)
        proc = subprocess.run(["git", "apply", "--check", str(patch)], cwd=base,
                              capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_rerun_preserves_validated_tasks(toy, workdir):
    path, shas = toy
    tasks = mine.mine_repo(str(path))
    real = next(t for t in tasks if t.fix_commit == shas["real_fix"])
    real.status = "valid"
    real.fail_to_pass = ["tests.test_core::test_clamp_at_hi"]
    real.save()

    again = mine.mine_repo(str(path))
    assert len(again) == 2
    reloaded = Task.load(real.path())
    assert reloaded.status == "valid"
    assert reloaded.fail_to_pass == ["tests.test_core::test_clamp_at_hi"]


def test_cli_mine(toy_repo, workdir):
    result = CliRunner().invoke(app, ["mine", str(toy_repo)])
    assert result.exit_code == 0, result.output
    assert "2 candidate tasks" in result.output
    assert len(list(Path(".hindfix/tasks").glob("*.json"))) == 2
    assert Path(".hindfix/meta.json").exists()


def test_clone_from_url(toy, workdir):
    """A file:// URL goes through the clone path into .hindfix/repo, and a rerun fetches."""
    path, shas = toy
    url = path.resolve().as_uri()
    tasks = mine.mine_repo(url)
    assert {t.fix_commit for t in tasks} == {shas["real_fix"], shas["fake_fix"]}
    meta = RepoMeta.load()
    assert Path(meta.path) == (workdir / ".hindfix" / "repo").resolve()
    assert meta.branch == "main"
    assert len(mine.mine_repo(url)) == 2  # reuse existing clone
