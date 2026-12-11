"""Issue #22: docker is the default backend; the local backend runs agents
unsandboxed, so agents other than oracle/noop need an explicit opt-in there,
and Docker being unavailable is one clear line, not a traceback."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hindfix import evaluate, models, report
from hindfix.cli import app
from hindfix.evaluate import UnsafeLocalRefused, check_local_agents
from hindfix.models import Config, RepoMeta, Result, SandboxConfig, Task, load_config
from hindfix.sandbox import DockerSandbox, DockerUnavailable, LocalSandbox, default_sandbox
from hindfix.validate import validate_tasks

SHIPPED = Path(__file__).parent.parent / "hindfix.toml"
AGENT = '[agents.claude]\ncmd = "true"\n'


# ---------------------------------------------------------------- config


def test_default_backend_is_docker(tmp_path):
    assert SandboxConfig().backend == "docker"
    assert SandboxConfig().allow_unsafe_local is False
    assert Config().sandbox.backend == "docker"
    assert load_config(tmp_path / "missing.toml").sandbox.backend == "docker"
    shipped = load_config(SHIPPED).sandbox
    assert shipped.backend == "docker" and shipped.allow_unsafe_local is False


def test_allow_unsafe_local_from_toml(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[sandbox]\nbackend = "local"\nallow_unsafe_local = true\n')
    assert load_config(p).sandbox.allow_unsafe_local is True
    p.write_text('[sandbox]\nallow_unsafe_local = "yes"\n')
    with pytest.raises(ValueError, match="allow_unsafe_local must be true or false"):
        load_config(p)


def test_explicit_local_backend_still_selects_local_sandbox():
    assert isinstance(default_sandbox(Config(sandbox=SandboxConfig(backend="local"))), LocalSandbox)


# ---------------------------------------------------------------- the gate


def test_gate_refuses_other_agents_on_local():
    with pytest.raises(UnsafeLocalRefused) as e:
        check_local_agents(["oracle", "claude", "claude"], "local", allowed=False)
    msg = str(e.value)
    assert "\n" not in msg and "claude" in msg and "oracle" not in msg
    assert "--unsafe-local" in msg and "allow_unsafe_local = true" in msg and ".hindfix/tasks" in msg


def test_gate_allows():
    assert check_local_agents(["oracle", "noop"], "local", allowed=False) == []
    assert check_local_agents(["claude", "noop"], "local", allowed=True) == ["claude"]
    assert check_local_agents(["claude"], "docker", allowed=False) == []


@pytest.fixture
def run_state(tmp_path: Path, monkeypatch) -> list[tuple[str, str]]:
    """cwd = tmp_path, with meta and one valid task. run_one is stubbed (no
    installs); returns the (agent, backend) pairs it was called with."""
    monkeypatch.chdir(tmp_path)
    RepoMeta(repo="toy", source="x", path=str(tmp_path), branch="main", newest_commit="a" * 40,
             oldest_commit="b" * 40, commits_scanned=1, candidates=1).save()
    Task(task_id="toy__00000001", repo="toy", base_commit="a" * 40, fix_commit="b" * 40,
         fix_date="2026-01-01T00:00:00+00:00", statement="Fix it", status=models.STATUS_VALID).save()
    ran: list[tuple[str, str]] = []

    def fake_run_one(sb, repo, task, agent, cfg, run_id, run_dir, hints=False):  # noqa: ANN001
        ran.append((agent.name, sb.name))
        return Result(run_id=run_id, task_id=task.task_id, agent=agent.name, sandbox=sb.name)

    monkeypatch.setattr(evaluate, "run_one", fake_run_one)
    return ran


def _invoke(*args: str):
    return CliRunner().invoke(app, list(args))


def test_cli_refuses_claude_on_local_from_config(run_state):
    Path("hindfix.toml").write_text('[sandbox]\nbackend = "local"\n' + AGENT)
    res = _invoke("run", "--agent", "claude", "--limit", "1")
    assert res.exit_code == 2
    assert "refusing to run claude on the local backend" in res.stderr
    assert "--unsafe-local" in res.stderr and "Traceback" not in res.output
    assert run_state == [] and not models.runs_dir().exists()


def test_cli_refuses_claude_with_sandbox_local_flag(run_state):
    Path("hindfix.toml").write_text(AGENT)  # backend: docker by default
    res = _invoke("run", "--agent", "claude", "--sandbox", "local")
    assert res.exit_code == 2 and "refusing to run claude" in res.stderr
    assert run_state == []


def test_cli_unsafe_local_flag_allows_with_warning(run_state):
    Path("hindfix.toml").write_text(AGENT)
    res = _invoke("run", "--agent", "claude", "--agent", "oracle", "--sandbox", "local", "--unsafe-local")
    assert res.exit_code == 0, res.output
    warnings = [ln for ln in res.stderr.splitlines() if "WARNING" in ln]
    assert len(warnings) == 1 and "claude" in warnings[0] and "NOT sandboxed" in warnings[0]
    assert run_state == [("claude", "local"), ("oracle", "local")]


def test_cli_allow_unsafe_local_config_allows_with_warning(run_state):
    Path("hindfix.toml").write_text('[sandbox]\nbackend = "local"\nallow_unsafe_local = true\n' + AGENT)
    res = _invoke("run", "--agent", "claude")
    assert res.exit_code == 0, res.output
    assert "WARNING" in res.stderr and "NOT sandboxed" in res.stderr
    assert run_state == [("claude", "local")]


def test_cli_oracle_and_noop_always_allowed_locally(run_state):
    res = _invoke("run", "--agent", "oracle", "--agent", "noop", "--sandbox", "local")
    assert res.exit_code == 0, res.output
    assert "WARNING" not in res.stderr
    assert run_state == [("oracle", "local"), ("noop", "local")]


def test_run_agents_gate_applies_to_a_given_local_sandbox(run_state):
    cfg = Config(agents={"claude": models.AgentConfig(name="claude", cmd="true")})  # docker in config...
    with pytest.raises(UnsafeLocalRefused):
        evaluate.run_agents(["claude"], config=cfg, sb=LocalSandbox())  # ...but the sandbox is local
    evaluate.run_agents(["claude"], config=cfg, sb=LocalSandbox(), unsafe_local=True)
    assert run_state == [("claude", "local")]


def test_cli_all_refuses_before_mining(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("hindfix.toml").write_text('[sandbox]\nbackend = "local"\n' + AGENT)
    res = _invoke("all", str(tmp_path / "no-such-repo"), "--agent", "claude")
    assert res.exit_code == 2 and "refusing to run claude" in res.stderr
    assert not (tmp_path / ".hindfix").exists()


# ---------------------------------------------------------------- validate / strength warning


def test_validate_on_local_warns(run_state, capsys):
    validate_tasks(config=Config(sandbox=SandboxConfig(backend="local")))
    err = capsys.readouterr().err.strip().splitlines()
    assert len(err) == 1
    assert "local backend" in err[0] and "install and test code runs on this machine" in err[0]


# ---------------------------------------------------------------- docker unavailable


def _fake_docker(tmp_path: Path) -> Path:
    """A PATH dir whose `docker` can't reach a daemon, like docker with Colima stopped."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "docker"
    exe.write_text("#!/bin/sh\necho 'Cannot connect to the Docker daemon at unix:///x/docker.sock. "
                   "Is the docker daemon running?' >&2\nexit 1\n")
    exe.chmod(0o755)
    return bin_dir


def test_docker_cli_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing on it
    with pytest.raises(DockerUnavailable, match="docker CLI is not on PATH"):
        DockerSandbox()


def test_docker_daemon_unreachable(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(_fake_docker(tmp_path)))
    with pytest.raises(DockerUnavailable) as e:
        DockerSandbox()
    assert "can't reach the Docker daemon (Cannot connect" in str(e.value)


@pytest.mark.parametrize("missing", [True, False], ids=["no-cli", "no-daemon"])
@pytest.mark.parametrize("command", [["validate"], ["strength"], ["run", "--agent", "noop"]])
def test_cli_docker_unavailable_is_one_line(run_state, tmp_path, monkeypatch, missing, command):
    path = tmp_path / "empty" if missing else _fake_docker(tmp_path)
    path.mkdir(exist_ok=True)
    monkeypatch.setenv("PATH", str(path) + ("" if missing else os.pathsep + "/usr/bin:/bin"))
    res = _invoke(*command)
    assert res.exit_code == 2, res.output
    lines = res.stderr.strip().splitlines()
    assert len(lines) == 1, res.stderr
    assert lines[0].startswith("hindfix: Docker is not available:")
    assert "colima start" in lines[0] and "--sandbox local" in lines[0] and "--unsafe-local" in lines[0]
    assert "Traceback" not in res.output


# ---------------------------------------------------------------- report


def _report_state(tmp_path: Path, claude_sandbox: str) -> None:
    RepoMeta(repo="toy", source="x", path="/tmp/toy", branch="main", newest_commit="a" * 40,
             oldest_commit="b" * 40, commits_scanned=1, candidates=1).save()
    Task(task_id="toy__00000001", repo="toy", base_commit="a" * 40, fix_commit="b" * 40,
         fix_date="2026-01-01T00:00:00+00:00", statement="Fix it", status=models.STATUS_VALID,
         fail_to_pass=["t"]).save()
    run = "20260101T000000Z"
    d = models.runs_dir() / run
    d.mkdir(parents=True)
    rows = [Result(run_id=run, task_id="toy__00000001", agent="oracle", resolved=True, f2p_total=1,
                   f2p_passed=1, sandbox="local"),
            Result(run_id=run, task_id="toy__00000001", agent="noop", f2p_total=1, sandbox="local"),
            Result(run_id=run, task_id="toy__00000001", agent="claude", resolved=True, f2p_total=1,
                   f2p_passed=1, sandbox=claude_sandbox)]
    (d / "results.jsonl").write_text("".join(r.to_json() + "\n" for r in rows))


def test_report_warns_about_local_agent_results(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _report_state(tmp_path, "local")
    md, html = (p.read_text() for p in report.write_report())
    head_md = md.split("## ", 1)[0]  # before the first section: the header
    assert "Warning: not sandboxed." in head_md
    assert "claude ran on the local backend" in head_md and "could have read the answer files" in head_md
    head_html = html.split("</header>", 1)[0]
    assert "Warning: not sandboxed." in head_html and "claude ran on the local backend" in head_html


def test_report_no_warning_for_docker_or_controls_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _report_state(tmp_path, "docker")  # oracle/noop ran locally: controls never trigger it
    for p in report.write_report():
        assert "not sandboxed" not in p.read_text()
