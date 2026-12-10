from pathlib import Path

from hindfix import models
from hindfix.hints import build_hints, changed_interface, interface, render_hints_prompt, hidden_test_names
from hindfix.models import Task, clean_statement

BASE = '''
LIMIT = 3
def build_args(url, opts):
    return []
class Queue:
    def add(self, job):
        pass
'''

FIX = '''
LIMIT = 3
PRESETS = {"2160p": 2160}
def build_args(url, opts, slots=1):
    return []
def system_appearance():
    return "dark"
def _private_helper():
    pass
class Queue:
    def add(self, job):
        pass
    def retry(self, job_id, force=False):
        pass
'''


def test_interface_shapes():
    i = interface(FIX)
    assert i["build_args"] == "build_args(url, opts, slots=1)"
    assert i["PRESETS"] == "PRESETS  (dict)"
    assert i["Queue.retry"] == "Queue.retry(self, job_id, force=False)"
    assert interface("def broken(:") == {}


def test_changed_interface_only_new_or_changed_and_used():
    used = {"build_args", "system_appearance", "retry", "PRESETS", "add", "LIMIT"}
    got = changed_interface(BASE, FIX, used)
    assert got == [
        "PRESETS  (dict)",
        "build_args(url, opts, slots=1)",
        "system_appearance()",
        "Queue.retry(self, job_id, force=False)",
    ]
    # unchanged (LIMIT, Queue.add) and unused (_private_helper) are left out
    assert not any("LIMIT" in g or "Queue.add" in g or "_private" in g for g in got)
    assert changed_interface(None, "def f(x): pass", {"f"}) == ["f(x)"]


def test_test_names_from_junit_ids():
    t = Task(task_id="x", repo="r", base_commit="a", fix_commit="b", fix_date="", statement="s",
             fail_to_pass=["tests.test_core::test_a", "tests.test_q.TestQueue::test_b[2160p-2160]"])
    assert hidden_test_names(t) == ["tests/test_core.py::test_a", "tests/test_q.py::TestQueue::test_b[2160p-2160]"]


def test_toy_hints_prompt(toy, workdir):
    from hindfix.mine import mine_repo

    path, shas = toy
    mine_repo(str(path))
    t = next(t for t in models.load_tasks() if t.fix_commit == shas["real_fix"])
    t.fail_to_pass = ["tests.test_core::test_clamp_at_hi"]
    h = build_hints(t, path, models.PYTHON)
    assert h["tests"] == ["tests/test_core.py::test_clamp_at_hi"]
    assert h["interface"] == []  # the fix changes clamp's body, not its signature
    prompt = render_hints_prompt(t, Path("/ws"), h)
    assert "tests/test_core.py::test_clamp_at_hi" in prompt
    assert "Existing tests must keep passing" in prompt
    assert "lo <= x <= hi" not in prompt  # never the solution


def test_clean_statement_strips_trailers():
    msg = "Add presets\n\nMore quality presets.\n\nCloses #21\n\nClaude-Session: https://claude.ai/code/session_x\nCo-Authored-By: A <a@b>"
    assert clean_statement(msg) == "Add presets\n\nMore quality presets.\n\nCloses #21"
    # a body line that merely looks like "Key: value" mid-message is kept
    assert clean_statement("Fix x\n\nNote: this matters\nmore text") == "Fix x\n\nNote: this matters\nmore text"
    # trailers without a separating blank line are left alone (not a trailer block)
    assert clean_statement("Subject line only: yes") == "Subject line only: yes"


def test_hints_refused_for_non_python(toy, workdir):
    import pytest as _pytest
    from hindfix.evaluate import run_agents
    from hindfix.mine import mine_repo
    from hindfix.models import Config, RepoConfig

    mine_repo(str(toy[0]))
    with _pytest.raises(ValueError, match="Python repos only"):
        run_agents(["noop"], config=Config(repo=RepoConfig(language="javascript")), hints=True)
