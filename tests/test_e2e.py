"""Milestone 3/4 checks on the toy repo: real installs, real subprocesses.

oracle must score 100% and noop 0%; a shell agent runs end to end in a
history-free workspace and its patch is scored.
"""
import sys
from pathlib import Path

import pytest

from hindfix import models
from hindfix.agents import parse_metrics
from hindfix.evaluate import run_agents
from hindfix.mine import mine_repo
from hindfix.models import AgentConfig, Config, RepoConfig, SandboxConfig
from hindfix.validate import validate_tasks

FAKE = Path(__file__).with_name("fake_agent.py")


def config(**agents: AgentConfig) -> Config:
    """Local backend on purpose (fast, no Docker), with the opt-in for fake agents."""
    return Config(repo=RepoConfig(), agents=dict(agents),
                  sandbox=SandboxConfig(backend="local", allow_unsafe_local=True))


def fake(mode: str = "fix", timeout_s: int = 120, **kw) -> AgentConfig:
    return AgentConfig(name=f"fake-{mode}", cmd=f"python {FAKE} {mode}", timeout_s=timeout_s, **kw)


@pytest.fixture
def validated(toy, workdir):
    """Toy repo mined and validated: one valid task (the clamp fix)."""
    path, shas = toy
    mine_repo(str(path))
    validate_tasks(config=config())
    valid = models.load_tasks(models.STATUS_VALID)
    assert [t.fix_commit for t in valid] == [shas["real_fix"]]
    return valid[0]


def results_by_agent(run_dir: Path) -> dict[str, models.Result]:
    return {r.agent: r for r in models.load_results(run_dir)}


def test_oracle_100_noop_0(validated):
    run_dir = run_agents(["oracle", "noop"], config=config())
    res = results_by_agent(run_dir)

    assert res["oracle"].resolved, res["oracle"].error
    assert (res["oracle"].f2p_passed, res["oracle"].f2p_total) == (1, 1)
    assert res["oracle"].p2p_passed == res["oracle"].p2p_total == 4
    assert res["oracle"].model_patch.strip() and "toymath/core.py" in res["oracle"].model_patch

    assert not res["noop"].resolved
    assert res["noop"].model_patch == ""
    assert (res["noop"].f2p_passed, res["noop"].p2p_passed) == (0, 4)

    for r in res.values():
        assert (run_dir / r.patch_path).exists() and (run_dir / r.log_path).exists()


def test_shell_agent_end_to_end(validated, monkeypatch):
    monkeypatch.setenv("HINDFIX_TEST_SECRET", "x")
    run_dir = run_agents(["fake-fix"], config=config(**{"fake-fix": fake("fix")}))
    r = results_by_agent(run_dir)["fake-fix"]
    log = (run_dir / r.log_path).read_text()

    assert r.resolved, r.error
    # leakage: the agent workspace has exactly one commit, no remotes, no tags
    assert "GIT_COMMITS=1" in log and "GIT_REMOTES=none" in log and "GIT_TAGS=none" in log
    assert "PROMPT_OK" in log and "HOME_IS_TEMP=True" in log
    assert "SECRET_VISIBLE=False" in log  # env vars not named in config stay out
    # the agent's test-file tampering is excluded from the patch
    assert "toymath/core.py" in r.model_patch and "tests/test_core.py" not in r.model_patch
    # metrics parsed from the agent's JSON
    assert (r.cost_usd, r.tokens, r.turns) == (0.0123, 120, 3)


def test_env_passthrough_named_only(validated, monkeypatch):
    monkeypatch.setenv("HINDFIX_TEST_SECRET", "x")
    agent = fake("fix", env=["HINDFIX_TEST_SECRET"])
    run_dir = run_agents(["fake-fix"], config=config(**{"fake-fix": agent}))
    assert "SECRET_VISIBLE=True" in (run_dir / results_by_agent(run_dir)["fake-fix"].log_path).read_text()


def test_agent_timeout_and_crash(validated):
    cfg = config(**{"fake-sleep": fake("sleep", timeout_s=3), "fake-crash": fake("crash")})
    run_dir = run_agents(["fake-sleep", "fake-crash"], config=cfg)
    res = results_by_agent(run_dir)
    assert res["fake-sleep"].timed_out and not res["fake-sleep"].resolved
    assert res["fake-sleep"].duration_s < 15
    assert res["fake-crash"].exit_code == 3 and res["fake-crash"].error == "agent exited 3"
    assert not res["fake-crash"].resolved


def test_unknown_agent_fails_fast(validated):
    with pytest.raises(ValueError, match="unknown agent"):
        run_agents(["nope"], config=config())


def test_parse_metrics_never_raises():
    assert parse_metrics("") == {}
    assert parse_metrics("not json at all") == {}
    assert parse_metrics('{"total_cost_usd": "free"}') == {}
    stream = '{"type":"system"}\n{"type":"result","num_turns":2,"total_cost_usd":1.5,"is_error":true,"subtype":"error_max_budget_usd"}'
    assert parse_metrics(stream) == {"cost_usd": 1.5, "turns": 2, "is_error": True, "subtype": "error_max_budget_usd"}


def test_parse_metrics_prefers_model_usage():
    out = ('{"type":"result","subtype":"success","is_error":false,"num_turns":4,"total_cost_usd":0.2,'
           '"usage":{"input_tokens":1,"output_tokens":1},'
           '"modelUsage":{"claude-sonnet-5-5":{"inputTokens":100,"outputTokens":50,"cacheReadInputTokens":10,'
           '"cacheCreationInputTokens":5,"costUSD":0.2},"claude-haiku-5-5":{"inputTokens":7,"outputTokens":3}}}')
    m = parse_metrics(out)
    assert m["tokens"] == 175 and m["turns"] == 4 and m["cost_usd"] == 0.2
    assert m["models"] == ["claude-haiku-5-5", "claude-sonnet-5-5"]


def test_run_selected_tasks_only(validated):
    run_dir = run_agents(["noop"], config=config(), task_ids=[validated.task_id])
    assert [r.task_id for r in models.load_results(run_dir)] == [validated.task_id]
    with pytest.raises(ValueError, match="not valid tasks"):
        run_agents(["noop"], config=config(), task_ids=["nope__123"])
