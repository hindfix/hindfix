from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from hindfix import report
from hindfix.models import (
    REJECT_FLAKY,
    REJECT_INSTALL_FAILED,
    STATUS_REJECTED,
    STATUS_VALID,
    RepoMeta,
    Result,
    Task,
    run_artifact_name,
    runs_dir,
)

OLD_RUN = "20260101T000000Z"
NEW_RUN = "20260102T000000Z"
EVIL = "<script>alert(1)</script>"


def _task(n: int, status: str, reason: str | None = None, statement: str = "") -> Task:
    return Task(
        task_id=f"toy__{n:08d}",
        repo="toy",
        base_commit=f"{n:040d}",
        fix_commit=f"{n + 1:040d}",
        fix_date=f"2026-0{n}-15T12:00:00+02:00",
        statement=statement or f"Fix bug number {n}",
        status=status,
        reject_reason=reason,
        fail_to_pass=["tests/test_m.py::test_x"],
    )


def _write_run(run_id: str, results: list[Result], missing: set[tuple[str, str]] = frozenset()) -> None:
    d = runs_dir() / run_id
    (d / "patches").mkdir(parents=True, exist_ok=True)
    (d / "logs").mkdir(parents=True, exist_ok=True)
    lines = []
    for r in results:
        name = run_artifact_name(r.task_id, r.agent)
        r.patch_path = f"patches/{name}.diff"
        r.log_path = f"logs/{name}.log"
        if (r.task_id, r.agent) not in missing:
            (d / r.patch_path).write_text(r.model_patch or "")
            (d / r.log_path).write_text(f"log {name}\n")
        lines.append(r.to_json())
    (d / "results.jsonl").write_text("\n".join(lines) + "\n")


def build_fixture_state() -> None:
    """Populate ./.hindfix with meta, 5 tasks and two runs (cwd must be set)."""
    RepoMeta(
        repo="toy",
        source="https://example.com/toy.git",
        path="/tmp/toy",
        branch="main",
        newest_commit="a" * 40,
        oldest_commit="b" * 40,
        commits_scanned=42,
        candidates=5,
    ).save()
    t1 = _task(1, STATUS_VALID, statement=f"Fix {EVIL} | pipe handling\n\nlong body")
    t2 = _task(2, STATUS_VALID)
    t3 = _task(3, STATUS_VALID)
    t4 = _task(4, STATUS_REJECTED, REJECT_INSTALL_FAILED)
    t5 = _task(5, STATUS_REJECTED, REJECT_FLAKY)
    for t in (t1, t2, t3, t4, t5):
        t.save()

    def R(run, task, agent, **kw) -> Result:
        kw.setdefault("f2p_total", 1)
        kw.setdefault("duration_s", 10.0)
        return Result(run_id=run, task_id=task.task_id, agent=agent, **kw)

    # older run: oracle failed t1, later superseded by a pass
    _write_run(
        OLD_RUN,
        [
            R(OLD_RUN, t1, "oracle", resolved=False, duration_s=99.0),
            R(OLD_RUN, t1, "noop"),
        ],
    )
    _write_run(
        NEW_RUN,
        [
            R(NEW_RUN, t1, "oracle", resolved=True, f2p_passed=1, duration_s=1.0, model_patch="diff --git a b\n"),
            R(NEW_RUN, t2, "oracle", resolved=True, f2p_passed=1, duration_s=2.0),
            R(NEW_RUN, t3, "oracle", resolved=True, f2p_passed=1, duration_s=3.0),
            R(NEW_RUN, t1, "noop", duration_s=1.0),
            R(NEW_RUN, t2, "noop", duration_s=1.0),
            R(NEW_RUN, t3, "noop", timed_out=True, exit_code=None, duration_s=900.0),
            R(NEW_RUN, t1, "claude", resolved=True, f2p_passed=1, duration_s=30.0, cost_usd=0.5, tokens=1000),
            R(NEW_RUN, t2, "claude", error="agent crashed", exit_code=1, duration_s=50.0),
            # a result for a rejected task is ignored
            R(NEW_RUN, t4, "claude", resolved=True),
        ],
        missing={(t2.task_id, "claude")},  # artifacts absent: no links
    )


@pytest.fixture
def state(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    build_fixture_state()
    return tmp_path


def _scoreboard_rows(md: str) -> dict[str, list[str]]:
    section = md.split("## Scoreboard", 1)[1].split("## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        if line.startswith("| ") and not line.startswith("| Agent") and "---" not in line:
            cells = [c.strip() for c in line.strip("|").split(" | ")]
            rows[cells[0]] = cells
    return rows


class _Checker(HTMLParser):
    VOID = {"meta", "br", "hr", "img", "input", "link", "col", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.tags: list[str] = []
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag == "a":
            self.hrefs.append(dict(attrs)["href"])
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"unbalanced </{tag}>, open: {self.stack[-3:]}"
        self.stack.pop()


def _parse(html: str) -> _Checker:
    c = _Checker()
    c.feed(html)
    c.close()
    assert c.stack == [], f"unclosed tags: {c.stack}"
    return c


def test_writes_both_files(state: Path):
    paths = report.write_report()
    assert [p.name for p in paths] == ["report.md", "report.html"]
    assert all(p.parent == Path(".hindfix") and p.exists() for p in paths)


def test_scoreboard(state: Path):
    md = report.write_report()[0].read_text()
    rows = _scoreboard_rows(md)
    assert list(rows) == ["claude", "oracle", "noop"]  # contestants by share, then calibration agents
    # agent, resolved (latest per task), pass rate (all attempts), per run, tests fixed,
    # median, timeouts, errors, cost, tokens
    assert rows["oracle"] == ["oracle", "3/3 (100%)", "3/4 (75%)", "0/1 · 3/3", "3/3 (100%)", "2.0", "0", "0", "n/a", "n/a"]
    assert rows["claude"] == [
        "claude", "1/2 (50%)", "1/2 (50%)", "1/2", "1/2 (50%)", "40.0", "0", "1",
        "$0.50 (1 of 2 known)", "1,000 (1 of 2 known)",
    ]
    assert rows["noop"] == ["noop", "0/3 (0%)", "0/4 (0%)", "0/1 · 0/3", "0/3 (0%)", "1.0", "1", "0", "n/a", "n/a"]


def test_repeated_runs_show_spread(tmp_path: Path, monkeypatch):
    """Two runs of the same agent: per-run scores in the scoreboard and the
    headline, and a task whose attempts disagreed is marked."""
    monkeypatch.chdir(tmp_path)
    build_fixture_state()
    t1, t2 = _task(1, STATUS_VALID), _task(2, STATUS_VALID)
    later = "20991231T000000Z"
    _write_run(later, [
        Result(run_id=later, task_id=t1.task_id, agent="claude", f2p_total=1, duration_s=5.0),  # was a pass
        Result(run_id=later, task_id=t2.task_id, agent="claude", resolved=True, f2p_total=1, f2p_passed=1,
               duration_s=5.0),  # was an error
    ])
    md_path, html_path = report.write_report()
    md = md_path.read_text()
    row = _scoreboard_rows(md)["claude"]
    assert row[1:4] == ["1/2 (50%)", "2/4 (50%)", "1/2 · 1/2"]
    assert "claude resolved 1 of 2 tasks (per run: 1/2, 1/2)" in md
    # a partial rerun (one task) is listed per run, but not in the headline
    rerun = "20991231T120000Z"
    _write_run(rerun, [Result(run_id=rerun, task_id=t1.task_id, agent="claude", resolved=True, f2p_total=1,
                              f2p_passed=1, duration_s=5.0)])
    md = report.write_report()[0].read_text()
    assert _scoreboard_rows(md)["claude"][3] == "1/2 · 1/2 · 1/1"
    assert "claude resolved 2 of 2 tasks (per run: 1/2, 1/2)" in md
    assert "passed 1 of 2 attempts" in md
    html = html_path.read_text()
    # claude on both tasks, plus oracle on t1 (failed in the old fixture run, passed in the new one)
    assert len(re.findall(r'class="cellbox c-\w+ mixed"', html)) == 3


def test_every_percentage_has_counts(state: Path):
    for p in report.write_report():
        text = p.read_text()
        text = re.sub(r"<style>.*?</style>", "", text, flags=re.S)  # CSS widths are not data
        for m in re.finditer(r"\d+%", text):
            before = text[max(0, m.start() - 12) : m.start()]
            assert re.search(r"\d+/\d+ \($", before), f"bare percentage in {p.name}: {before!r}{m.group()}"


def test_latest_result_wins(state: Path):
    ctx = report.build_context(Path(".hindfix"))
    t1 = next(t for t in ctx["tasks"] if t.task_id == "toy__00000001")
    oracle = t1.cells[ctx["agents"].index("oracle")]
    assert oracle.status == "pass"
    assert "f2p 1/1" in oracle.detail
    assert ctx["run_ids"] == [OLD_RUN, NEW_RUN]


def test_task_table(state: Path):
    ctx = report.build_context(Path(".hindfix"))
    ids = [t.task_id for t in ctx["tasks"]]
    assert ids == ["toy__00000003", "toy__00000002", "toy__00000001"]  # valid only, newest fix first
    t3 = ctx["tasks"][0]
    by_agent = dict(zip(ctx["agents"], t3.cells))
    assert by_agent["noop"].status == "timeout"
    assert by_agent["claude"].label == "—"
    t2 = ctx["tasks"][1]
    claude_t2 = dict(zip(ctx["agents"], t2.cells))["claude"]
    assert claude_t2.status == "error" and claude_t2.links == []
    assert t3.fix_date == "2026-03-15"

    md = report.write_report()[0].read_text()
    assert "f2p 1/1" in md and "timeout" in md and "—" in md


def test_rejected_by_reason(state: Path):
    for p in report.write_report():
        text = p.read_text()
        assert "5 candidates, 3 valid, 2 rejected" in text
        assert "install_failed: 1" in text
        assert "flaky: 1" in text
        assert "no_failing_test" not in text
        assert "42" in text and "aaaaaaaa..bbbbbbbb" in text and "main" in text


def test_links_point_to_existing_files(state: Path):
    md_path, html_path = report.write_report()
    hrefs = _parse(html_path.read_text()).hrefs
    md_hrefs = re.findall(r"\]\(([^)]+)\)", md_path.read_text())
    assert hrefs and sorted(hrefs) == sorted(md_hrefs)
    # 7 results with artifacts on valid tasks x (patch + log)
    assert len(hrefs) == 14
    for h in hrefs:
        assert not Path(h).is_absolute()
        assert (html_path.parent / h).resolve().is_file(), h
    assert not any(OLD_RUN in h for h in hrefs)  # every old result was superseded


def test_links_relative_to_custom_out_dir(state: Path):
    out = state / "elsewhere" / "deep"
    _, html_path = report.write_report(out)
    hrefs = _parse(html_path.read_text()).hrefs
    assert hrefs
    for h in hrefs:
        assert (out / h).resolve().is_file(), h


def test_html_escaping(state: Path):
    # an agent name with markup, too
    _write_run(
        "20260103T000000Z",
        [Result(run_id="20260103T000000Z", task_id="toy__00000002", agent=EVIL, f2p_total=1)],
        missing={("toy__00000002", EVIL)},  # "/" in the name: no artifact files
    )
    md_path, html_path = report.write_report()
    html = html_path.read_text()
    assert "<script" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    md = md_path.read_text()
    assert "<script" not in md
    assert "\\|" in md  # pipe in statement escaped for GFM tables
    _parse(html)


def test_html_well_formed(state: Path):
    html = report.write_report()[1].read_text()
    c = _parse(html)
    assert c.tags.count("table") == 2
    assert "Caveats" in html and "<code>--since</code>" in html
    # self-contained: no external resources
    assert not re.search(r"""(src|href)=["']?(https?:)?//""", html)
    assert "prefers-color-scheme: dark" in html
    for label in ("pass", "fail", "timeout", "error"):
        assert f'badge s-{label}" title="' in html


def test_caveats(state: Path):
    for p in report.write_report():
        text = p.read_text()
        for needle in ("commit messages", "training data", "--since", "restores", "conftest.py", "local backend", "--sandbox docker", "subscription"):
            assert needle in text, (p.name, needle)


def test_sandbox_caveat_follows_backend():
    assert "local backend" in report._with_sandbox_caveat([], {"local"})[-1][1]
    docker = report._with_sandbox_caveat([], {"docker"})[-1][1]
    assert "container" in docker and "local backend" not in docker
    assert report._with_sandbox_caveat([], {"local", "docker"})[-1][1].startswith("Mixed")


def test_empty_state(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no meta, no tasks, no runs
    md_path, html_path = report.write_report()
    for p in (md_path, html_path):
        text = p.read_text()
        assert "No runs yet." in text
        assert "unknown" in text
        assert "Caveats" in text
    c = _parse(html_path.read_text())
    assert "table" not in c.tags


def test_tasks_but_no_runs(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _task(1, STATUS_VALID).save()
    md = report.write_report()[0].read_text()
    assert "No runs yet." in md and "1 candidates, 1 valid, 0 rejected" in md


def test_fraction():
    assert report.fraction(3, 10) == "3/10 (30%)"
    assert report.fraction(0, 0) == "0/0 (0%)"
    assert report.fraction(2, 3) == "2/3 (67%)"
