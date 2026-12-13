"""CI support: HINDFIX_STATE_DIR, the JSON summary and the control-check exit code. No Docker."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hindfix import cli, models, report
from hindfix.cli import app
from hindfix.models import STATUS_VALID, RepoMeta, Result
from test_report import _scoreboard_rows, _task, _write_run, build_fixture_state

LATER = "20260103T000000Z"


def _invoke(*args: str):
    return CliRunner().invoke(app, list(args))


def _rerun(agent: str, resolved: dict[int, bool], run_id: str = LATER) -> None:
    """A newer run in which `agent` gets the given outcome per fixture task number."""
    _write_run(run_id, [
        Result(run_id=run_id, task_id=_task(n, STATUS_VALID).task_id, agent=agent, resolved=ok,
               f2p_total=1, f2p_passed=int(ok), duration_s=1.0)
        for n, ok in resolved.items()
    ])


@pytest.fixture
def state(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HINDFIX_STATE_DIR", raising=False)
    build_fixture_state()
    return tmp_path


def _keep_agents(*agents: str) -> None:
    for f in Path(".hindfix/runs").glob("*/results.jsonl"):
        keep = [ln for ln in f.read_text().splitlines() if json.loads(ln)["agent"] in agents]
        f.write_text("".join(ln + "\n" for ln in keep))


# ---------------------------------------------------------------- state dir


def test_state_dir_default_and_override(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HINDFIX_STATE_DIR", raising=False)
    assert models.state_dir() == Path(".hindfix")
    monkeypatch.setenv("HINDFIX_STATE_DIR", "elsewhere/state")
    assert models.state_dir() == Path("elsewhere/state")  # relative: to the cwd
    assert models.tasks_dir() == Path("elsewhere/state/tasks")
    assert models.runs_dir() == Path("elsewhere/state/runs")
    assert models.meta_path() == Path("elsewhere/state/meta.json")
    assert models.validation_logs_dir() == Path("elsewhere/state/validation")
    monkeypatch.setenv("HINDFIX_STATE_DIR", str(tmp_path / "abs"))
    assert models.tasks_dir() == tmp_path / "abs" / "tasks"
    monkeypatch.setenv("HINDFIX_STATE_DIR", "")  # empty means unset
    assert models.state_dir() == Path(".hindfix")


def test_state_dir_writing(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HINDFIX_STATE_DIR", "ci-state")
    build_fixture_state()
    assert not Path(".hindfix").exists()
    assert len(list(Path("ci-state/tasks").glob("*.json"))) == 5
    assert Path("ci-state/meta.json").exists()
    assert Path("ci-state/runs/20260102T000000Z/results.jsonl").exists()
    paths = report.write_report()
    assert [p.parent for p in paths] == [Path("ci-state")] * 2 and all(p.exists() for p in paths)
    assert not Path(".hindfix").exists()


def test_state_dir_reading(tmp_path: Path, monkeypatch):
    """State under .hindfix is invisible once the override points elsewhere, and visible when pointed at it."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HINDFIX_STATE_DIR", raising=False)
    build_fixture_state()
    monkeypatch.setenv("HINDFIX_STATE_DIR", "empty")
    assert models.load_tasks() == []
    assert report.build_context(Path("empty"))["agents"] == []
    monkeypatch.setenv("HINDFIX_STATE_DIR", str(tmp_path / ".hindfix"))
    assert len(models.load_tasks()) == 5
    assert RepoMeta.load().repo == "toy"
    assert report.build_context(Path("x"))["agents"] == ["claude", "oracle", "noop"]


def test_state_dir_cli_report(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HINDFIX_STATE_DIR", "ci-state")
    build_fixture_state()
    res = _invoke("report")
    assert res.exit_code == 0, res.output
    assert Path("ci-state/report.md").exists() and not Path(".hindfix").exists()


# ---------------------------------------------------------------- JSON summary


def test_json_summary_matches_report(state: Path):
    res = _invoke("report", "--json", "out/summary.json")
    assert res.exit_code == 0, res.output
    data = json.loads(Path("out/summary.json").read_text())
    assert data["run_ids"] == ["20260101T000000Z", "20260102T000000Z"]
    assert data["tasks"] == 3
    assert data["controls_ok"] is True and data["control_problems"] == []
    no_tokens = {"tokens": None, "tokens_in": None, "tokens_cached": None, "tokens_out": None}
    assert data["agents"]["oracle"] == {"resolved": 3, "total": 3, "pct": 100.0, "cost_usd": None,
                                        "cost_known": 0, "cost_estimated": False, "cost_estimated_count": 0,
                                        "cost_estimated_usd": None, **no_tokens, "median_s": 2.0,
                                        "runtimes": []}  # controls: no runtime reported
    assert data["agents"]["noop"]["resolved"] == 0 and data["agents"]["noop"]["median_s"] == 1.0
    assert data["agents"]["claude"] == {"resolved": 1, "total": 2, "pct": 50.0, "cost_usd": 0.5,
                                        "cost_known": 1, "cost_estimated": False, "cost_estimated_count": 0,
                                        "cost_estimated_usd": None, **no_tokens, "tokens": 1000,
                                        "median_s": 40.0, "runtimes": []}  # ran on local
    assert data["filters"] == {"after_cutoff": False, "drop_weak": False, "weak_below": 0.8,
                               "cutoff_threshold": None}
    rows = _scoreboard_rows(Path(".hindfix/report.md").read_text())  # same numbers as the scoreboard
    for agent, a in data["agents"].items():
        assert rows[agent][1].startswith(f"{a['resolved']}/{a['total']} ")
        assert rows[agent][5] == f"{a['median_s']:.1f}"


def test_json_summary_after_cutoff(state: Path):
    Path("hindfix.toml").write_text('[agents.claude]\ncmd = "true"\ncutoff = "2026-02-01"\n')
    res = _invoke("report", "--after-cutoff", "--json", "s.json")
    assert res.exit_code == 0, res.output
    data = json.loads(Path("s.json").read_text())
    assert data["tasks"] == 2  # task 1 (fixed 2026-01-15) is before the cutoff
    assert data["filters"]["after_cutoff"] is True and data["filters"]["cutoff_threshold"] == "2026-02-01"
    assert data["agents"]["claude"]["resolved"] == 0 and data["agents"]["claude"]["total"] == 1
    assert data["agents"]["oracle"]["total"] == 2
    rows = _scoreboard_rows(Path(".hindfix/report.md").read_text())
    assert rows["claude"][1] == "0/1 (0%)" and rows["oracle"][1] == "2/2 (100%)"


def test_json_summary_drop_weak(state: Path):
    t1 = _task(1, STATUS_VALID)
    t1.test_strength = {"caught": 2, "total": 10}
    t1.save()
    res = _invoke("report", "--drop-weak", "--json", "s.json")
    assert res.exit_code == 0, res.output
    data = json.loads(Path("s.json").read_text())
    ctx = report.build_context(Path(".hindfix"), drop_weak=True)
    assert data["filters"]["drop_weak"] is True
    assert data["tasks"] == len(ctx["tasks"]) == 2
    assert data["agents"]["claude"]["total"] == 1


def test_json_summary_empty_state(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HINDFIX_STATE_DIR", raising=False)
    res = _invoke("report", "--json", "s.json")
    assert res.exit_code == 0, res.output
    data = json.loads(Path("s.json").read_text())
    assert data["agents"] == {} and data["tasks"] == 0 and data["controls_ok"] is True


# ---------------------------------------------------------------- exit codes


def test_healthy_controls_exit_0(state: Path):
    res = _invoke("report")
    assert res.exit_code == 0 and res.stderr == ""


def test_oracle_below_100_exits_3(state: Path):
    _rerun("oracle", {1: True, 2: False, 3: True})
    res = _invoke("report", "--json", "s.json")
    assert res.exit_code == 3
    assert res.stderr.strip().splitlines() == ["control check failed: oracle resolved 2/3 (67%), expected 100%"]
    assert Path(".hindfix/report.md").exists()  # report and JSON are still written
    data = json.loads(Path("s.json").read_text())
    assert data["controls_ok"] is False
    assert data["control_problems"] == ["oracle resolved 2/3 (67%), expected 100%"]


def test_noop_resolving_exits_3(state: Path):
    _rerun("noop", {1: True})
    res = _invoke("report")
    assert res.exit_code == 3
    assert res.stderr.strip() == "control check failed: noop resolved 1/3 (33%), expected 0%"


def test_both_controls_broken_two_lines(state: Path):
    _rerun("oracle", {1: False})
    _rerun("noop", {2: True}, run_id="20260104T000000Z")
    res = _invoke("report")
    assert res.exit_code == 3
    assert len(res.stderr.strip().splitlines()) == 2


def test_no_fail_on_controls(state: Path):
    _rerun("oracle", {1: False})
    res = _invoke("report", "--no-fail-on-controls")
    assert res.exit_code == 0
    assert "control check failed: oracle" in res.stderr  # still said, just not fatal


def test_controls_absent_is_not_a_failure(state: Path):
    _keep_agents("claude")
    res = _invoke("report", "--json", "s.json")
    assert res.exit_code == 0 and res.stderr == ""
    data = json.loads(Path("s.json").read_text())
    assert list(data["agents"]) == ["claude"] and data["controls_ok"] is True


def test_only_oracle_run_and_broken(state: Path):
    """A control that ran alone is still checked; the other, not run, is ignored."""
    _keep_agents("oracle")
    _rerun("oracle", {3: False})
    res = _invoke("report")
    assert res.exit_code == 3 and "noop" not in res.stderr


# ---------------------------------------------------------------- hindfix all


@pytest.fixture
def all_args(state: Path, monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "mine", lambda *a, **k: calls.append("mine"))
    monkeypatch.setattr(cli, "validate", lambda *a, **k: calls.append("validate"))
    monkeypatch.setattr(cli, "run", lambda *a, **k: calls.append("run"))
    return calls, ["all", "toyrepo", "--agent", "claude"]


def test_all_healthy_exits_0(all_args):
    calls, args = all_args
    res = _invoke(*args, "--json", "s.json")
    assert res.exit_code == 0, res.output
    assert calls == ["mine", "validate", "run"]
    assert json.loads(Path("s.json").read_text())["controls_ok"] is True


def test_all_propagates_exit_3(all_args):
    calls, args = all_args
    _rerun("oracle", {1: False})
    res = _invoke(*args)
    assert res.exit_code == 3 and calls == ["mine", "validate", "run"]
    assert "control check failed: oracle" in res.stderr
    assert Path(".hindfix/report.md").exists()


def test_all_no_fail_on_controls(all_args):
    _, args = all_args
    _rerun("noop", {1: True})
    res = _invoke(*args, "--no-fail-on-controls")
    assert res.exit_code == 0
