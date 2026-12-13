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
    AgentConfig,
    Config,
    RepoMeta,
    Result,
    Task,
    load_config,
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


def test_result_records_runtime_and_old_results_read_default():
    assert Result.from_dict({"run_id": "r", "task_id": "t", "agent": "a"}).runtime == "default"
    r = Result(run_id="r", task_id="t", agent="a", sandbox="docker", runtime="gvisor")
    assert Result.from_dict(__import__("json").loads(r.to_json())).runtime == "gvisor"


def _docker_runs(runtimes: dict[str, list[str]]) -> None:
    """Fixture state, then a run where each agent's results (one per task) ran
    on the docker backend with the given runtimes."""
    build_fixture_state()
    tasks = [f"toy__{n:08d}" for n in (1, 2, 3)]
    results = [Result(run_id="20260103T000000Z", task_id=t, agent=a, f2p_total=1, sandbox="docker",
                      runtime=rts[i % len(rts)], duration_s=1.0)
               for a, rts in runtimes.items() for i, t in enumerate(tasks)]
    _write_run("20260103T000000Z", results)


def test_report_shows_container_runtime(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _docker_runs({"claude": ["gvisor"], "codex": ["gvisor"]})
    md_path, html_path = report.write_report()
    md, html = md_path.read_text(), html_path.read_text()
    assert "- **Container runtime:** gVisor (runsc) for all agents" in md
    assert "<dt>Container runtime</dt><dd>gVisor (runsc) for all agents</dd>" in html
    assert "user-space kernel" in md  # the gVisor caveat
    ctx = report.build_context(Path(".hindfix"))
    assert report.summary_dict(ctx)["agents"]["claude"]["runtimes"] == ["gvisor"]
    assert report.summary_dict(ctx)["agents"]["oracle"]["runtimes"] == []  # controls: not reported


def test_report_runtime_mixed_and_default(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _docker_runs({"claude": ["default", "gvisor"], "codex": ["default"]})
    md = report.write_report()[0].read_text()
    assert ("- **Container runtime:** claude: Docker's default (runc) and gVisor (runsc) (mixed); "
            "codex: Docker's default (runc)") in md


def test_no_runtime_line_without_docker_results(state: Path):
    md = report.write_report()[0].read_text()  # the fixture's agents ran on local
    assert "Container runtime" not in md and "user-space kernel" not in md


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


# ---------------------------------------------------------------- training cutoff
# Fixture fix dates: t1 2026-01-15, t2 2026-02-15, t3 2026-03-15. claude ran t1 (pass) and t2 (error).


def _cfg(**cutoffs: str | None) -> Config:
    return Config(agents={name: AgentConfig(name=name, cmd="true", cutoff=c) for name, c in cutoffs.items()})


def _section(md: str, title: str) -> str:
    return md.split(f"## {title}", 1)[1].split("\n## ", 1)[0]


def _without_timestamp(text: str) -> str:
    return re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC", "", text)


def test_no_cutoff_report_unchanged(state: Path):
    """No hindfix.toml, or agents without a cutoff: no cutoff section, warning or filter note."""
    plain = [_without_timestamp(p.read_text()) for p in report.write_report()]
    no_cutoff = [_without_timestamp(p.read_text()) for p in report.write_report(config=_cfg(claude=None))]
    assert plain == no_cutoff
    for text in plain:
        # (the fixture's claude results ran on the local backend, so the not-sandboxed warning is expected)
        assert "Training cutoff" not in text and "may reflect memorised fixes" not in text
        assert "--after-cutoff is on" not in text
    ctx = report.build_context(Path(".hindfix"))
    assert ctx["cutoff_rows"] == [] and ctx["cutoff_warnings"] == [] and ctx["cutoff_filter_text"] == ""


def test_cutoff_split_counts(state: Path):
    md_path, html_path = report.write_report(config=_cfg(claude="2026-02-01"))
    md = md_path.read_text()
    section = _section(md, "Training cutoff")
    rows = [ln for ln in section.splitlines() if ln.startswith("| claude")]
    assert rows == ["| claude | 2026-02-01 | 1/1 (100%) | 0/1 (0%) | 0 |  |"]
    assert "may reflect memorised fixes" not in md  # 1 before, 1 after: not "most"
    assert "| oracle" not in section and "| noop" not in section  # built-ins have no cutoff
    assert _scoreboard_rows(md)["claude"][1] == "1/2 (50%)"  # the scoreboard itself is unchanged
    html = html_path.read_text()
    assert "<h2>Training cutoff</h2>" in html and "most tasks predate" not in html
    assert _parse(html).tags.count("table") == 3


def test_cutoff_day_itself_counts_as_before(state: Path):
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-15"})
    (row,) = ctx["cutoff_rows"]
    assert (row.before, row.after) == ("1/2 (50%)", "no tasks")


def test_cutoff_warning_when_most_tasks_predate(state: Path):
    md_path, html_path = report.write_report(config=_cfg(claude="2026-03-01"))
    md = md_path.read_text()
    assert "| claude | 2026-03-01 | 1/2 (50%) | no tasks | 0 | **most tasks predate the cutoff** |" in md
    warning = "claude: 2 of 2 dated tasks were fixed on or before its training cutoff (2026-03-01)"
    assert f"**Warning:** {warning}" in md.split("## Scoreboard")[0]  # in the header, not only the table
    html = html_path.read_text()
    assert f"Warning: {warning}" in html and "most tasks predate the cutoff" in html
    _parse(html)


def test_hints_entry_shares_the_agent_cutoff(state: Path):
    _write_run("20260103T000000Z", [
        Result(run_id="20260103T000000Z", task_id="toy__00000003", agent="claude+hints", resolved=True,
               f2p_total=1, f2p_passed=1),
    ])
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-01"})
    by = {c.agent: c for c in ctx["cutoff_rows"]}
    assert (by["claude+hints"].before, by["claude+hints"].after) == ("no tasks", "1/1 (100%)")


def test_undated_tasks_excluded_and_counted(state: Path):
    t6 = _task(6, STATUS_VALID)
    t6.fix_date = ""
    t6.save()
    run = "20260103T000000Z"
    _write_run(run, [
        Result(run_id=run, task_id=t6.task_id, agent="claude", resolved=True, f2p_total=1, f2p_passed=1),
        Result(run_id=run, task_id=t6.task_id, agent="oracle", resolved=True, f2p_total=1, f2p_passed=1),
    ])
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-01"})
    (row,) = ctx["cutoff_rows"]
    assert (row.before, row.after, row.unknown) == ("1/1 (100%)", "0/1 (0%)", 1)
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-01"}, after_cutoff=True)
    assert "2 of 4 tasks remain; 1 without a fix date excluded." in ctx["cutoff_filter_text"]
    assert t6.task_id not in [t.task_id for t in ctx["tasks"]]


def test_after_cutoff_filters(state: Path):
    md_path, html_path = report.write_report(after_cutoff=True, config=_cfg(claude="2026-02-01"))
    md = md_path.read_text()
    note = ("Filter --after-cutoff is on: only fixes dated after 2026-02-01 (the cutoff of claude, the latest "
            "among the compared agents). 2 of 3 tasks remain.")
    assert f"**{note}**" in md
    assert note in html_path.read_text()
    rows = _scoreboard_rows(md)
    assert rows["oracle"][1] == "2/2 (100%)"
    assert rows["noop"][1] == "0/2 (0%)"
    assert rows["claude"][1] == "0/1 (0%)"
    assert "toy__00000001" not in md and "toy__00000002" in md and "toy__00000003" in md
    assert "| claude | 2026-02-01 | no tasks | 0/1 (0%) | 0 |  |" in md
    # the latest cutoff among the compared agents wins
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-01", "noop": "2026-03-01"},
                               after_cutoff=True)
    assert [t.task_id for t in ctx["tasks"]] == ["toy__00000003"]
    assert "after 2026-03-01 (the cutoff of noop," in ctx["cutoff_filter_text"]
    # a cutoff for an agent that isn't in the runs doesn't count
    ctx = report.build_context(Path(".hindfix"), cutoffs={"claude": "2026-02-01", "other": "2026-12-01"},
                               after_cutoff=True)
    assert len(ctx["tasks"]) == 2


def test_after_cutoff_nothing_left(state: Path):
    md_path, html_path = report.write_report(after_cutoff=True, config=_cfg(claude="2026-06-01"))
    for p in (md_path, html_path):
        text = p.read_text()
        assert "0 of 3 tasks remain" in text
        assert "No tasks left to score: none of the 3 tasks run has a fix dated after 2026-06-01" in text
        assert "No runs yet" not in text
        assert "No tasks after the training cutoff" in text
    _parse(html_path.read_text())


def test_after_cutoff_without_any_cutoff(state: Path):
    md = report.write_report(after_cutoff=True)[0].read_text()
    assert "no compared agent has a cutoff in hindfix.toml, so nothing was filtered: 3 tasks scored" in md
    assert _scoreboard_rows(md)["oracle"][1] == "3/3 (100%)"


def test_cutoff_percentages_have_counts(state: Path):
    for p in report.write_report(after_cutoff=True, config=_cfg(claude="2026-02-01")):
        text = re.sub(r"<style>.*?</style>", "", p.read_text(), flags=re.S)
        for m in re.finditer(r"\d+%", text):
            before = text[max(0, m.start() - 12) : m.start()]
            assert re.search(r"\d+/\d+ \($", before), f"bare percentage in {p.name}: {before!r}{m.group()}"


def test_cli_after_cutoff(state: Path):
    from typer.testing import CliRunner
    from hindfix.cli import app

    Path("hindfix.toml").write_text('[agents.claude]\ncmd = "true"\ncutoff = "2026-02-01"\n')
    res = CliRunner().invoke(app, ["report", "--after-cutoff"])
    assert res.exit_code == 0, res.output
    assert "2 of 3 tasks remain" in Path(".hindfix/report.md").read_text()
    Path("hindfix.toml").write_text('[agents.claude]\ncmd = "true"\ncutoff = "early 2026"\n')
    res = CliRunner().invoke(app, ["report"])
    assert res.exit_code == 2
    assert '[agents.claude] cutoff must be a date written "YYYY-MM-DD"' in res.output


def test_cutoff_config(tmp_path: Path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[agents.a]\ncmd = "true"\ncutoff = "2026-03-01"\n[agents.b]\ncmd = "true"\ncutoff = 2025-12-31\n'
                 '[agents.c]\ncmd = "true"\n')
    agents = load_config(p).agents
    assert agents["a"].cutoff == "2026-03-01"
    assert agents["b"].cutoff == "2025-12-31"  # an unquoted TOML date works too
    assert agents["c"].cutoff is None
    for bad in ('"2026-3-1"', '"2026-02-30"', '"March 2026"', '"2026-03-01T00:00:00"', "2026"):
        p.write_text(f'[agents.a]\ncmd = "true"\ncutoff = {bad}\n')
        with pytest.raises(ValueError, match=r'\[agents\.a\] cutoff must be a date written "YYYY-MM-DD"'):
            load_config(p)


def test_shipped_config_sets_no_cutoff():
    cfg = load_config(Path(__file__).parent.parent / "hindfix.toml")
    assert "claude" in cfg.agents
    assert all(a.cutoff is None for a in cfg.agents.values())


# ---------------------------------------------------------------- test strength
# Fixture: t1 weak (5/10), t2 exactly at the 0.8 threshold (8/10), t3 unmeasured (error).
# claude passed t1 only; oracle passed all three; noop passed none.


def _set_strength(**by_task: dict | None) -> None:
    for name, ts in by_task.items():
        t = Task.load(runs_dir().parent / "tasks" / f"toy__{int(name[1:]):08d}.json")
        t.test_strength = ts
        t.save()


def _ts(caught: int, total: int, **kw) -> dict:
    return {"caught": caught, "total": total, "missed": [], "variants": [], **kw}


@pytest.fixture
def strength_state(state: Path) -> Path:
    _set_strength(t1=_ts(5, 10), t2=_ts(8, 10), t3=_ts(0, 0, error="no variants"))
    return state


def test_classify_boundaries():
    c = report.classify_strength
    assert c(_ts(8, 10)) == "strong"  # exactly at the threshold
    assert c(_ts(7, 10)) == "weak"
    assert c(_ts(10, 10)) == "strong"
    assert c(_ts(0, 5)) == "weak"
    assert c(_ts(7, 10), 0.7) == "strong"  # 0.7 is exact, not 0.7000000000000001
    assert c(_ts(3, 10), 0.3) == "strong"
    assert c(_ts(0, 5), 0) == "strong"
    assert c(_ts(4, 5), 1) == "weak" and c(_ts(5, 5), 1) == "strong"
    assert c(None) == c({}) == "unmeasured"
    assert c(_ts(0, 0)) == "unmeasured"
    assert c(_ts(9, 10, error="boom")) == "unmeasured"


def test_no_strength_report_unchanged(state: Path):
    """No test_strength anywhere: no section, column or marker, whatever the threshold."""
    plain = [_without_timestamp(p.read_text()) for p in report.write_report()]
    other = [_without_timestamp(p.read_text()) for p in report.write_report(weak_below=0.3)]
    assert plain == other
    for text in plain:
        assert "Test strength" not in text and "(unverified)" not in text and 'class="unv"' not in text
        assert "--drop-weak" not in text
    assert report.build_context(Path(".hindfix"))["strength_counts"] is None
    # --drop-weak without any score drops nothing and says so; the tables are unchanged
    md = report.write_report(drop_weak=True)[0].read_text()
    assert "no task has a test-strength score" in md and "nothing was dropped: 3 tasks scored" in md
    assert "Test strength" not in md and "(unverified)" not in md
    assert _scoreboard_rows(md) == _scoreboard_rows(plain[0])


def test_strength_counts_and_split_scores(strength_state: Path):
    md = report.write_report()[0].read_text()
    sec = _section(md, "Test strength")
    assert "Tasks: 1 strong, 1 weak, 1 unmeasured." in sec
    assert "at least 0.8" in sec
    assert "equivalent mutant" in sec
    ctx = report.build_context(Path(".hindfix"))
    rows = {r.agent: r for r in ctx["strength_rows"]}
    # claude: passed t1 (weak), errored on t2 (strong)
    assert (rows["claude"].all_tasks, rows["claude"].strong_only) == ("1/2 (50%)", "0/1 (0%)")
    assert rows["claude"].unverified == "1 of 1 passes"
    assert (rows["oracle"].all_tasks, rows["oracle"].strong_only) == ("3/3 (100%)", "1/1 (100%)")
    assert (rows["noop"].all_tasks, rows["noop"].strong_only) == ("0/3 (0%)", "0/1 (0%)")
    assert "| claude | 1/2 (50%) | 0/1 (0%) | 1 of 1 passes |" in sec
    # the threshold moves the classes
    ctx = report.build_context(Path(".hindfix"), weak_below=0.5)
    assert ctx["strength_counts"] == {"strong": 2, "weak": 0, "unmeasured": 1}
    ctx = report.build_context(Path(".hindfix"), weak_below=0.9)
    assert ctx["strength_counts"] == {"strong": 0, "weak": 2, "unmeasured": 1}


def test_strength_column_and_unverified_markers(strength_state: Path):
    md_path, html_path = report.write_report()
    md, html = md_path.read_text(), html_path.read_text()
    tasks_md = _section(md, "Tasks")
    assert "| Task | Fix date | Test strength |" in tasks_md
    rows = {re.search(r"toy__0000000\d", ln).group(): ln for ln in tasks_md.splitlines() if "`toy__" in ln}
    assert "| 5/10 |" in rows["toy__00000001"]
    assert "| 8/10 |" in rows["toy__00000002"]
    assert "| – |" in rows["toy__00000003"]
    # claude's pass on the weak t1 is marked; oracle's pass on it is not
    cells = [c.strip() for c in rows["toy__00000001"].strip("|").split(" | ")]
    heads = [c.strip() for c in tasks_md.strip().splitlines()[0].strip("|").split(" | ")]
    assert "(unverified)" in cells[heads.index("claude")]
    assert "(unverified)" not in cells[heads.index("oracle")]
    assert md.count("(unverified)") == 1
    # html: one visible marker, on the claude cell only
    assert html.count('<span class="unv"') == 1
    assert html.count('class="cellbox c-pass unverified"') == 1
    assert "Test strength</th>" in html and ">5/10</span>" in html and ">–</span>" in html
    _parse(html)


def test_controls_never_unverified(strength_state: Path):
    # oracle passes the weak task and is still not marked or counted
    ctx = report.build_context(Path(".hindfix"))
    marked = {(t.task_id, a) for t in ctx["tasks"] for a, c in zip(ctx["agents"], t.cells) if c.unverified}
    assert marked == {("toy__00000001", "claude")}
    rows = {r.agent: r for r in ctx["strength_rows"]}
    assert rows["oracle"].unverified == rows["noop"].unverified == "–"
    # still in the tables
    assert "oracle" in ctx["agents"] and "noop" in ctx["agents"]


def test_drop_weak(strength_state: Path):
    md_path, html_path = report.write_report(drop_weak=True)
    md = md_path.read_text()
    note = ("Filter --drop-weak is on: 1 of 3 tasks dropped for weak tests (fewer than 0.8 of the broken "
            "variants caught); 2 remain, including tasks without a strength score.")
    assert f"**{note}**" in md and note in html_path.read_text()
    assert "toy__00000001" not in md and "toy__00000002" in md and "toy__00000003" in md
    rows = _scoreboard_rows(md)
    assert rows["oracle"][1] == "2/2 (100%)"
    assert rows["claude"][1] == "0/1 (0%)"
    assert "Tasks: 1 strong, 0 weak, 1 unmeasured." in md
    assert "(unverified)" not in md
    _parse(html_path.read_text())


def test_drop_weak_with_after_cutoff(strength_state: Path):
    # the cutoff drops t1 (Jan 15); drop-weak then looks at t2 and t3 only: none weak
    md_path, html_path = report.write_report(drop_weak=True, after_cutoff=True, config=_cfg(claude="2026-02-01"))
    md, html = md_path.read_text(), html_path.read_text()
    assert "Filter --after-cutoff is on: only fixes dated after 2026-02-01" in md
    assert "Filter --drop-weak is on: 0 of 2 tasks dropped" in md
    assert "Filter --after-cutoff is on" in html and "Filter --drop-weak is on" in html
    assert "toy__00000001" not in md and "toy__00000002" in md
    # make t2 weak: the cutoff leaves {t2, t3}, drop-weak then removes t2
    _set_strength(t2=_ts(1, 10))
    md = report.write_report(drop_weak=True, after_cutoff=True, config=_cfg(claude="2026-02-01"))[0].read_text()
    assert "2 of 3 tasks remain" in md
    assert "Filter --drop-weak is on: 1 of 2 tasks dropped" in md
    assert "toy__00000002" not in md and "toy__00000003" in md
    assert _scoreboard_rows(md)["oracle"][1] == "1/1 (100%)"


def test_drop_weak_nothing_left(strength_state: Path):
    _set_strength(t2=_ts(1, 10), t3=_ts(1, 10))
    paths = report.write_report(drop_weak=True)
    for p in paths:
        text = p.read_text()
        assert "No tasks left to score: all 3 tasks run have weak tests" in text
        assert "No tasks left after dropping weak tests" in text
        assert "3 of 3 tasks dropped" in text
    assert "## Test strength" not in paths[0].read_text()
    assert "<h2>Test strength</h2>" not in paths[1].read_text()
    _parse(paths[1].read_text())


def test_weak_below_validation(strength_state: Path):
    from typer.testing import CliRunner
    from hindfix.cli import app

    for bad in ("1.5", "-0.1", "nan"):
        res = CliRunner().invoke(app, ["report", "--weak-below", bad])
        assert res.exit_code == 2, bad
        assert "--weak-below" in res.output and "fraction from 0 to 1" in res.output
    assert CliRunner().invoke(app, ["report", "--weak-below", "abc"]).exit_code == 2
    with pytest.raises(ValueError, match="fraction from 0 to 1"):
        report.build_context(Path(".hindfix"), weak_below=2)
    res = CliRunner().invoke(app, ["report", "--weak-below", "0.5", "--drop-weak"])
    assert res.exit_code == 0, res.output
    assert "Tasks: 2 strong, 0 weak, 1 unmeasured." in Path(".hindfix/report.md").read_text()
    for edge in ("0", "1"):
        assert CliRunner().invoke(app, ["report", "--weak-below", edge]).exit_code == 0


def test_strength_percentages_have_counts(strength_state: Path):
    for p in report.write_report(drop_weak=True):
        text = re.sub(r"<style>.*?</style>", "", p.read_text(), flags=re.S)
        for m in re.finditer(r"\d+%", text):
            before = text[max(0, m.start() - 12) : m.start()]
            assert re.search(r"\d+/\d+ \($", before), f"bare percentage in {p.name}: {before!r}{m.group()}"
