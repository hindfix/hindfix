import pytest

from hindfix.mine import split_files
from hindfix.models import JAVASCRIPT, PYTHON, RepoConfig, get_profile, load_config


@pytest.mark.parametrize("path,expected", [
    ("tests/test_a.py", True),
    ("pkg/test/helpers.py", True),
    ("pkg/test_a.py", True),
    ("pkg/a_test.py", True),
    ("conftest.py", True),
    ("pkg/core.py", False),
    ("pkg/testing.py", False),
    ("docs/tests.md", False),
])
def test_python_test_files(path, expected):
    assert PYTHON.is_test_file(path) is expected


@pytest.mark.parametrize("path,expected", [
    ("src/a.test.ts", True),
    ("src/a.spec.js", True),
    ("src/__tests__/a.js", True),
    ("test/helpers.js", True),
    ("src/a.ts", False),
    ("src/testing.js", False),
])
def test_javascript_test_files(path, expected):
    assert JAVASCRIPT.is_test_file(path) is expected


def test_runnable_excludes_support_files():
    assert PYTHON.is_runnable_test_file("tests/test_a.py")
    assert not PYTHON.is_runnable_test_file("tests/conftest.py")
    assert not PYTHON.is_runnable_test_file("tests/data.json")
    assert JAVASCRIPT.is_runnable_test_file("src/a.test.ts")


def test_split_files_uses_profile():
    js_diff = {"src/a.ts": 3, "src/a.test.ts": 10}
    assert split_files(js_diff, PYTHON) is None  # no python source change
    assert split_files(js_diff, JAVASCRIPT) == (["src/a.test.ts"], ["src/a.ts"])


def test_repo_config_defaults_come_from_profile():
    py = RepoConfig()
    assert "pytest" in py.test and py.profile is PYTHON
    js = RepoConfig(language="javascript")
    assert js.install == "npm ci" and "{junit}" in js.test
    assert RepoConfig(language="javascript", test="custom {junit} {files}").test == "custom {junit} {files}"


def test_unknown_language_fails_fast():
    with pytest.raises(ValueError, match="unknown language"):
        get_profile("cobol")
    with pytest.raises(ValueError):
        RepoConfig(language="cobol")


def test_load_config_reads_language(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[repo]\nlanguage = "javascript"\n')
    assert load_config(p).repo.profile is JAVASCRIPT


def test_dependency_dirs_are_outside_the_tamper_check(tmp_path):
    from types import SimpleNamespace
    from hindfix.evaluate import changed_protected_files
    from hindfix.models import JAVASCRIPT
    assert JAVASCRIPT.is_dependency_path("node_modules/.pnpm/x/node_modules/x/test/a.js")
    assert JAVASCRIPT.is_dependency_path("packages/a/node_modules/b/index.js")
    assert not JAVASCRIPT.is_dependency_path("src/node_modules_helper.ts")
    ws = tmp_path / "ws"
    ws.mkdir()
    from hindfix.sandbox import host_git, init_single_commit
    (ws / ".gitignore").write_text("node_modules\n")
    init_single_commit(ws)
    dep = ws / "node_modules/deep-is/test"
    dep.mkdir(parents=True)
    (dep / "cmp.js").write_text("x")
    (ws / "test").mkdir()
    (ws / "test/planted.test.ts").write_text("x")  # a real tamper is still caught
    assert changed_protected_files(SimpleNamespace(workspace=ws), JAVASCRIPT, []) == ["test/planted.test.ts"]


def test_prompt_names_the_repo_language(tmp_path):
    from types import SimpleNamespace
    from hindfix.agents import render_prompt
    from hindfix.models import JAVASCRIPT, PYTHON
    task = SimpleNamespace(statement="fix: query strings lose their plus signs")
    ws = SimpleNamespace(agent_path="/workspace")
    js = render_prompt(task, ws, JAVASCRIPT)
    assert js.startswith("You are in a JavaScript/TypeScript repository at /workspace.")
    assert "Python" not in js
    assert render_prompt(task, ws, PYTHON).startswith("You are in a Python repository at /workspace.")
    assert render_prompt(task, ws).startswith("You are in a Python repository")  # default unchanged
