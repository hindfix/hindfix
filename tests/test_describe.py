"""hindfix describe: linked issues, AI rewrite, fallbacks, prompt and report.

No network and no real model: GitHub fetches are monkeypatched and the rewrite
command is a small python script printing fixed output."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hindfix import describe, report
from hindfix.agents import render_prompt
from hindfix.models import (
    STATUS_VALID,
    Config,
    DescribeConfig,
    RepoMeta,
    Result,
    Task,
    clean_statement,
    load_config,
    load_tasks,
)

from test_report import _scoreboard_rows, _section, _without_timestamp, _write_run, build_fixture_state

RAW = "fix: write ESC as \\u001b instead of TOML 1.1-only \\e (#41)\n\nSigned-off-by: Dev <dev@example.com>"


def _task(n: int, statement: str = RAW, **kw) -> Task:
    return Task(task_id=f"widget__{n:08d}", repo="widget", base_commit="a" * 40, fix_commit="b" * 40,
                fix_date=f"2026-0{n}-01T00:00:00Z", statement=statement, status=STATUS_VALID,
                gold_patch="diff --git a/w.py b/w.py\n-x\n+y\n", fail_to_pass=["tests/test_w.py::test_esc"], **kw)


@pytest.fixture
def repo_state(tmp_path: Path, monkeypatch) -> Path:
    """cwd with .hindfix/meta.json pointing at a git checkout whose origin is on GitHub."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin", "git@github.com:acme/widget.git"],
                   check=True)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    RepoMeta(repo="widget", source="x", path=str(checkout), branch="main", newest_commit="", oldest_commit="",
             commits_scanned=0, candidates=0).save()
    return work


def _fake_github(monkeypatch, issues: dict[int, dict]) -> list[int]:
    calls: list[int] = []

    def fetch(owner, repo, n):
        assert (owner, repo) == ("acme", "widget")
        calls.append(n)
        return issues.get(n)

    monkeypatch.setattr(describe, "fetch_issue", fetch)
    return calls


def _rewriter(tmp_path: Path, output: str, exit_code: int = 0) -> Config:
    """A rewrite command that saves its stdin and prints `output`."""
    script = tmp_path / "fake_rewriter.py"
    script.write_text(
        "import sys, pathlib\n"
        f"pathlib.Path({str(tmp_path / 'prompt.txt')!r}).write_text(sys.stdin.read())\n"
        f"sys.stdout.write({output!r})\n"
        f"sys.exit({exit_code})\n"
    )
    return Config(describe=DescribeConfig(cmd=f"{sys.executable} {script}", timeout_s=30))


GOOD = json.dumps({"report": "Dumping a string containing the escape character produces a document that "
                             "TOML 1.0 parsers reject.", "commit_hint": "solution"})


def _quiet(_msg: str) -> None:
    pass


# ---------------------------------------------------------------- references and text


def test_issue_refs():
    assert describe.issue_refs("Fix crash (#12)\n\nFixes #7, closes #9. Resolves: #7") == [7, 9, 12]
    assert describe.issue_refs("Bump version 1.2 #3") == []
    url = "fixes https://github.com/acme/widget/issues/88 and see https://github.com/other/x/issues/5"
    assert describe.issue_refs(url, "acme", "widget") == [88]


@pytest.mark.parametrize("url", ["https://github.com/acme/widget.git", "https://github.com/acme/widget",
                                 "git@github.com:acme/widget.git", "ssh://git@github.com/acme/widget.git"])
def test_parse_github_remote(url):
    assert describe.parse_github_remote(url) == ("acme", "widget")


def test_non_github_remote():
    assert describe.parse_github_remote("https://gitlab.com/acme/widget.git") is None
    assert describe.parse_github_remote("/some/local/path") is None


def test_issue_text_strips_patches_and_caps():
    body = ("It crashes.\n<!-- template: describe the bug -->\n```python\nimport w\nw.dumps('\\x1b')\n```\n"
            "Suggested fix:\n```diff\n--- a/w.py\n+++ b/w.py\n-x\n+y\n```\n"
            "```\n+ a\n- b\n+ c\n```\nThanks")
    text = describe.issue_text({"title": "dumps breaks on ESC", "body": body})
    assert text.startswith("dumps breaks on ESC\n\nIt crashes.")
    assert "w.dumps" in text  # a reproduction stays
    assert "+++ b/w.py" not in text and "+ a" not in text and "template" not in text
    assert text.count("[patch removed]") == 2
    long = describe.issue_text({"title": "t", "body": "x" * 10000})
    assert len(long) < 4100 and long.endswith("[... truncated]")


# ---------------------------------------------------------------- describe_tasks


ISSUE_GOOD = json.dumps({"report": "Writing a string with ESC gives a document TOML 1.0 parsers reject.",
                         "commit_hint": "solution", "issue_hint": "some"})
ISSUE_7 = {7: {"title": "Output rejected by TOML 1.0 parsers",
               "body": "Writing a string with ESC gives invalid TOML. The cause is _escape() in w.py."}}


def test_issue_found_is_rewritten(repo_state, monkeypatch, tmp_path):
    _task(1, statement="Escape ESC properly\n\nFixes #7").save()
    calls = _fake_github(monkeypatch, ISSUE_7)
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, ISSUE_GOOD), log=_quiet)
    assert o.action == "issue+rewrite" and o.detail.startswith("issue #7 rewritten")
    (t,) = load_tasks()
    assert (t.statement_source, t.statement_ref, t.commit_hint, t.issue_hint) == \
        ("issue+rewrite", "acme/widget#7", "solution", "some")
    assert t.prompt_statement == "Writing a string with ESC gives a document TOML 1.0 parsers reject."
    assert t.statement == "Escape ESC properly\n\nFixes #7"  # original kept
    assert calls == [7]
    prompt = (tmp_path / "prompt.txt").read_text()
    # the rewriter gets the issue next to the commit, diff and tests, and is told what to keep and drop
    assert "=== issue\nOutput rejected by TOML 1.0 parsers" in prompt and "_escape() in w.py" in prompt
    assert "Escape ESC properly" in prompt and "+y" in prompt and "tests/test_w.py::test_esc" in prompt
    assert "keep its reproduction" in prompt and "Drop everything in it about the" in prompt and '"issue_hint"' in prompt


def test_issue_rewrite_failure_never_uses_raw_issue(repo_state, monkeypatch, tmp_path):
    _task(1, statement="Escape ESC properly\n\nFixes #7").save()
    _fake_github(monkeypatch, ISSUE_7)
    logs: list[str] = []
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, "garbage"), log=logs.append)
    assert o.action == "commit" and "rewrite of issue #7 failed" in o.detail
    assert any(m.startswith("warning:") and "issue #7" in m for m in logs)
    (t,) = load_tasks()
    assert t.statement_source == "commit" and t.prompt_statement is None and t.statement_ref is None


def test_no_rewrite_uses_raw_issue(repo_state, monkeypatch, tmp_path):
    _task(1, statement="Escape ESC properly\n\nFixes #7").save()
    _fake_github(monkeypatch, ISSUE_7)
    (o,) = describe.describe_tasks(rewrite=False, config=_rewriter(tmp_path, "unused", 3), log=_quiet)
    assert (o.action, o.detail) == ("issue", "issue #7")
    (t,) = load_tasks()
    assert (t.statement_source, t.statement_ref, t.commit_hint, t.issue_hint) == ("issue", "acme/widget#7", None, None)
    assert t.prompt_statement == "Output rejected by TOML 1.0 parsers\n\n" + ISSUE_7[7]["body"]
    assert not (tmp_path / "prompt.txt").exists()  # no rewrite ran


def test_pr_linking_an_issue(repo_state, monkeypatch, tmp_path):
    _task(1, statement="fix: write ESC as \\u001b (#41)").save()
    calls = _fake_github(monkeypatch, {
        41: {"title": "Write ESC as u001b", "body": "This changes the encoder. Closes #40", "pull_request": {}},
        40: {"title": "ESC in strings produces invalid TOML", "body": "tomllib refuses to parse the output."},
    })
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, ISSUE_GOOD), log=_quiet)
    assert o.action == "issue+rewrite" and o.detail.startswith("issue #40 via PR #41 rewritten")
    (t,) = load_tasks()
    assert t.statement_ref == "acme/widget#40"
    prompt = (tmp_path / "prompt.txt").read_text()
    assert "ESC in strings produces invalid TOML" in prompt
    assert "encoder" not in prompt  # the PR body is never used
    assert calls == [41, 40]


def test_pr_without_issue_falls_to_rewrite(repo_state, monkeypatch, tmp_path):
    _task(1).save()
    _fake_github(monkeypatch, {41: {"title": "Write ESC", "body": "Encode it differently.", "pull_request": {}}})
    cfg = _rewriter(tmp_path, f"Here you go:\n```json\n{GOOD}\n```\n")
    (o,) = describe.describe_tasks(config=cfg, log=_quiet)
    assert o.action == "rewrite"
    (t,) = load_tasks()
    assert t.statement_source == "rewrite" and t.commit_hint == "solution" and t.statement_ref is None
    assert t.prompt_statement.startswith("Dumping a string containing the escape character")
    prompt = (tmp_path / "prompt.txt").read_text()
    # the rewriter sees the cleaned message, the diff and the failing tests' names
    assert "instead of TOML 1.1-only" in prompt and "Signed-off-by" not in prompt
    assert "+y" in prompt and "tests/test_w.py::test_esc" in prompt
    assert '"commit_hint"' in prompt and "Do NOT mention the cause" in prompt


def test_no_issue_rewrite(repo_state, monkeypatch, tmp_path):
    _task(1, statement="Fix the encoder so ESC is written as u001b everywhere").save()
    calls = _fake_github(monkeypatch, {})
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, GOOD), log=_quiet)
    assert o.action == "rewrite" and calls == []  # no reference, no lookup


@pytest.mark.parametrize("output,code,why", [
    ("not json at all", 0, "no JSON object"),
    ('{"commit_hint": "some"}', 0, 'no "report"'),
    (GOOD, 1, "exited 1"),
])
def test_rewrite_failure_keeps_commit(repo_state, monkeypatch, tmp_path, output, code, why):
    _task(1).save()
    _fake_github(monkeypatch, {})
    logs: list[str] = []
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, output, code), log=logs.append)
    assert o.action == "commit" and why in o.detail
    assert any(m.startswith("warning:") and why in m for m in logs)
    (t,) = load_tasks()
    assert t.statement_source == "commit" and t.prompt_statement is None and t.commit_hint is None


def test_rewrite_timeout(repo_state, monkeypatch, tmp_path):
    _task(1).save()
    _fake_github(monkeypatch, {})
    cfg = Config(describe=DescribeConfig(cmd=f"{sys.executable} -c 'import time; time.sleep(30)'", timeout_s=1))
    (o,) = describe.describe_tasks(config=cfg, log=_quiet)
    assert o.action == "commit" and "timed out" in o.detail


def test_github_down_falls_back_and_stops_asking(repo_state, monkeypatch, tmp_path):
    _task(1).save()
    _task(2).save()
    calls = []

    def down(owner, repo, n):
        calls.append(n)
        raise describe.GitHubUnavailable("GitHub rate limit reached")

    monkeypatch.setattr(describe, "fetch_issue", down)
    logs: list[str] = []
    outcomes = describe.describe_tasks(config=_rewriter(tmp_path, GOOD), log=logs.append)
    assert [o.action for o in outcomes] == ["rewrite", "rewrite"]
    assert calls == [41]  # one failed request, then no more
    assert sum("rate limit" in m for m in logs) == 1


def test_non_github_origin_skips_issues(repo_state, monkeypatch, tmp_path):
    subprocess.run(["git", "-C", RepoMeta.load().path, "remote", "set-url", "origin",
                    "https://gitlab.com/acme/widget.git"], check=True)
    _task(1).save()
    calls = _fake_github(monkeypatch, {41: {"title": "x" * 30, "body": ""}})
    (o,) = describe.describe_tasks(config=_rewriter(tmp_path, GOOD), log=_quiet)
    assert o.action == "rewrite" and calls == []


def test_skip_force_limit_and_flags(repo_state, monkeypatch, tmp_path):
    for n in (1, 2, 3):
        _task(n).save()
    _fake_github(monkeypatch, {})
    cfg = _rewriter(tmp_path, GOOD)
    # newest first, like `run --limit`
    assert [o.task_id for o in describe.describe_tasks(limit=2, config=cfg, log=_quiet)] == \
        ["widget__00000003", "widget__00000002"]
    actions = [o.action for o in describe.describe_tasks(config=cfg, log=_quiet)]
    assert actions == ["skipped", "skipped", "rewrite"]
    # --force with a failing rewrite never erases an existing description
    bad = _rewriter(tmp_path, "garbage")
    describe.describe_tasks(task_ids=["widget__00000001"], force=True, config=bad, log=_quiet)
    t1 = Task.load(Path(".hindfix/tasks/widget__00000001.json"))
    assert t1.statement_source == "rewrite" and t1.prompt_statement
    # --no-rewrite: no issue means the commit message stays
    _task(4).save()
    (o,) = describe.describe_tasks(task_ids=["widget__00000004"], rewrite=False, config=cfg, log=_quiet)
    assert o.action == "commit"
    with pytest.raises(ValueError, match="not valid task ids"):
        describe.describe_tasks(task_ids=["nope"], config=cfg, log=_quiet)


def test_parse_rewrite_variants():
    assert describe.parse_rewrite(GOOD).commit_hint == "solution"
    assert describe.parse_rewrite('{"report": "r", "commit_hint": "SOME "}') == describe.Rewrite("r", "some")
    assert describe.parse_rewrite('{"report": "r", "commit_hint": "lots", "issue_hint": "none"}') == \
        describe.Rewrite("r", None, "none")
    envelope = json.dumps({"type": "result", "result": f"```json\n{ISSUE_GOOD}\n```"})
    assert describe.parse_rewrite(envelope).issue_hint == "some"
    with pytest.raises(ValueError):
        describe.parse_rewrite('{"report": "  "}')


# ---------------------------------------------------------------- prompt, task files, config


def test_render_prompt_uses_prompt_statement():
    ws = SimpleNamespace(agent_path="/workspace")
    t = _task(1)
    assert "instead of TOML 1.1-only" in render_prompt(t, ws) and "Signed-off-by" not in render_prompt(t, ws)
    t.prompt_statement = "Output with ESC is rejected by TOML 1.0 parsers."
    p = render_prompt(t, ws)
    assert "Output with ESC is rejected" in p and "1.1-only" not in p


def test_clean_statement_drops_squash_separator():
    squash = ("Fix invalid TOML (#732)\n\n* Fix invalid TOML\n\nDetails here.\n\n"
              "Co-Authored-By: A <a@example.com>\n\n* Add PR number to changelog entry\n\n"
              "Co-Authored-By: A <a@example.com>\n\n---------\n\nCo-authored-by: B <b@example.com>")
    assert clean_statement(squash) == ("Fix invalid TOML (#732)\n\n* Fix invalid TOML\n\nDetails here.\n\n"
                                       "Co-Authored-By: A <a@example.com>\n\n* Add PR number to changelog entry")
    assert clean_statement("Reject non-ASCII digits (#728)\n\nFixes #727\n\n---------") == \
        "Reject non-ASCII digits (#728)\n\nFixes #727"
    assert clean_statement("fix: a --- b\n\nbody\n----\nmore") == "fix: a --- b\n\nbody\n----\nmore"  # not trailing
    assert clean_statement("---") == "---"


def test_old_task_files_load(tmp_path: Path):
    old = {"task_id": "x__1", "repo": "x", "base_commit": "a", "fix_commit": "b", "fix_date": "2025-01-01",
           "statement": "fix it", "statement_source": "commit", "gold_patch": "", "test_files": [],
           "fail_to_pass": [], "pass_to_pass": [], "status": "valid", "reject_reason": None}
    p = tmp_path / "x__1.json"
    p.write_text(json.dumps(old))
    t = Task.load(p)
    assert (t.prompt_statement, t.statement_ref, t.commit_hint, t.issue_hint, t.statement_source) == \
        (None, None, None, None, "commit")
    del old["statement_source"]
    p.write_text(json.dumps(old))
    assert Task.load(p).statement_source == "commit"


def test_describe_config(tmp_path: Path):
    assert "--tools \"\"" in Config().describe.cmd and "claude-sonnet-5-5" in Config().describe.cmd
    toml = tmp_path / "hindfix.toml"
    toml.write_text('[describe]\ncmd = "my-rewriter"\ntimeout_s = 5\n')
    assert load_config(toml).describe == DescribeConfig(cmd="my-rewriter", timeout_s=5)
    shipped = load_config(Path(__file__).parent.parent / "hindfix.toml").describe
    assert shipped.cmd.startswith("claude -p --model claude-sonnet-5-5") and '--tools ""' in shipped.cmd


# ---------------------------------------------------------------- report


def test_report_unchanged_without_describe(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    build_fixture_state()
    md = report.write_report()[0].read_text()
    assert "Task descriptions" not in md
    assert "Task statements come from commit messages" in md
    assert report.build_context(Path(".hindfix"))["source_rows"] == []


def test_report_split_by_source(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    build_fixture_state()  # claude: t1 pass, t2 error; t3 not run by claude
    before = [_without_timestamp(p.read_text()) for p in report.write_report()]
    tasks = {t.task_id: t for t in load_tasks()}
    t1, t2, t3 = (tasks[f"toy__0000000{n}"] for n in (1, 2, 3))
    t1.prompt_statement, t1.statement_source = "From the issue", "issue+rewrite"
    t2.prompt_statement, t2.statement_source, t2.commit_hint = "Rewritten", "rewrite", "some"
    for t in (t1, t2):
        t.save()
    _write_run("20260103T000000Z", [Result(run_id="20260103T000000Z", task_id=t3.task_id, agent="claude",
                                           resolved=True, f2p_passed=1, f2p_total=1)])
    md_path, html_path = report.write_report()
    md = md_path.read_text()
    section = _section(md, "Task descriptions")
    rows = [ln for ln in section.splitlines() if ln.startswith("| ")]
    assert rows[0] == "| Agent | Resolved, rewritten issue | Resolved, rewritten commit | Resolved, commit message |"
    assert "| claude | 1/1 (100%) | 0/1 (0%) | 1/1 (100%) |" in rows
    assert not any(r.startswith(("| oracle", "| noop")) for r in rows)
    assert _scoreboard_rows(md)["claude"][1] == "2/3 (67%)"
    assert "Task descriptions shown to agents: 1 rewritten issue, 1 rewritten commit, 1 commit message." in md
    html = html_path.read_text()
    assert "<h2>Task descriptions</h2>" in html and "Resolved, rewritten commit" in html
    assert before != [_without_timestamp(md), _without_timestamp(html)]


def test_report_single_source_has_no_split(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    build_fixture_state()
    for t in load_tasks(STATUS_VALID):
        t.prompt_statement, t.statement_source = "rewritten", "rewrite"
        t.save()
    md = report.write_report()[0].read_text()
    assert "## Task descriptions" not in md
    assert "Task descriptions shown to agents: 3 rewritten commit." in md
