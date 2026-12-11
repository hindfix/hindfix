"""Token breakdowns and estimated costs: agents that report tokens but no
cost (Codex, Gemini) get a cost estimated from their `price` at report time."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hindfix import report
from hindfix.agents import agent_stdout, format_run, parse_metrics
from hindfix.models import (STATUS_VALID, AgentConfig, Config, RepoMeta, Result, Task, load_config, load_results,
                            run_artifact_name, runs_dir)
from hindfix.sandbox import RunResult

RUN = "20260301T000000Z"
PRICE = {"input": 1.00, "cached_input": 0.05, "output": 5.00}


# ---------------------------------------------------------------- price config


def test_price_parses_and_defaults_cached_input(tmp_path):
    p = tmp_path / "hindfix.toml"
    p.write_text('[agents.codex]\ncmd = "x"\nprice = { input = 1.00, cached_input = 0.05, output = 5 }\n'
                 '[agents.other]\ncmd = "x"\nprice = { input = 2, output = 8 }\n'
                 '[agents.none]\ncmd = "x"\n')
    cfg = load_config(p)
    assert cfg.agents["codex"].price == {"input": 1.0, "cached_input": 0.05, "output": 5.0}
    assert cfg.agents["other"].price == {"input": 2.0, "cached_input": 2.0, "output": 8.0}
    assert cfg.agents["none"].price is None


@pytest.mark.parametrize("price, match", [
    ({"input": 1, "output": 5, "cache": 0.1}, "unknown key 'cache'; known: input, cached_input, output"),
    ({"input": 1}, "output is required"),
    ({"output": 1}, "input is required"),
    ({"input": -1, "output": 5}, "input must be a number of USD per million tokens, 0 or more"),
    ({"input": "1", "output": 5}, "input must be a number"),
    ({"input": True, "output": 5}, "input must be a number"),
    ({"input": float("nan"), "output": 5}, "input must be a number"),
    ([1, 5], "price must be a table"),
    (1.0, "price must be a table"),
])
def test_price_validation(price, match):
    with pytest.raises(ValueError, match=r"\[agents\.codex\] price"):
        AgentConfig(name="codex", cmd="x", price=price)
    with pytest.raises(ValueError, match=match.replace("(", r"\(").replace(")", r"\)")):
        AgentConfig(name="codex", cmd="x", price=price)


def test_shipped_codex_example_price_is_valid():
    """The commented [agents.codex] example in hindfix.toml parses, price included."""
    import tomllib

    text = (Path(__file__).parent.parent / "hindfix.toml").read_text()
    block = text.split("# [agents.codex]", 1)[1].split("\n\n", 1)[0]
    lines = ["[agents.codex]"] + [ln.removeprefix("# ") for ln in block.splitlines()[1:]]
    raw = tomllib.loads("\n".join(lines))["agents"]["codex"]
    a = AgentConfig(name="codex", **raw)
    assert a.price == PRICE
    assert set(a.home_files) == {".codex/auth.json", ".codex/config.toml"}
    assert a.inject == [] and a.allow_hosts == ["chatgpt.com", "ab.chatgpt.com", "auth.openai.com"]


# ---------------------------------------------------------------- breakdown parsing


def test_codex_breakdown_sums_turns():
    out = "\n".join(json.dumps(e) for e in [
        {"type": "thread.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                                             "cache_write_input_tokens": 10,
                                             "output_tokens": 20, "reasoning_output_tokens": 5}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
    ])
    assert parse_metrics(out) == {"turns": 2, "tokens": 132, "tokens_in": 110, "tokens_cached": 80,
                                  "tokens_out": 22}


def test_claude_usage_input_excludes_cache():
    """Claude's usage.input_tokens leaves out cache reads and creations: tokens_in adds all three."""
    out = json.dumps({"type": "result", "total_cost_usd": 0.5, "num_turns": 3,
                      "usage": {"input_tokens": 10, "cache_creation_input_tokens": 200,
                                "cache_read_input_tokens": 3000, "output_tokens": 40}})
    m = parse_metrics(out)
    assert m["tokens"] == 3250 and m["cost_usd"] == 0.5
    assert (m["tokens_in"], m["tokens_cached"], m["tokens_out"]) == (3210, 3000, 40)


def test_claude_model_usage_breakdown():
    out = json.dumps({"type": "result", "total_cost_usd": 0.2, "usage": {"input_tokens": 1, "output_tokens": 1},
                      "modelUsage": {
                          "claude-sonnet-5-5": {"inputTokens": 10, "outputTokens": 50, "cacheReadInputTokens": 1000,
                                                "cacheCreationInputTokens": 100},
                          "claude-haiku-5": {"inputTokens": 5, "outputTokens": 5}}})
    m = parse_metrics(out)
    assert m["tokens"] == 1170
    assert (m["tokens_in"], m["tokens_cached"], m["tokens_out"]) == (1115, 1000, 55)


def test_gemini_stream_json_breakdown():
    out = "\n".join(json.dumps(e) for e in [
        {"type": "init", "model": "gemini-3.1-pro"},
        {"type": "result", "status": "success",
         "stats": {"total_tokens": 530, "input_tokens": 400, "output_tokens": 100, "cached": 300,
                   "models": {"gemini-3.1-pro": {"total_tokens": 530}}}},
    ])
    m = parse_metrics(out)
    assert m["tokens"] == 530 and m["models"] == ["gemini-3.1-pro"]
    # thinking tokens (in the total only) count as output
    assert (m["tokens_in"], m["tokens_cached"], m["tokens_out"]) == (400, 300, 130)


def test_gemini_json_breakdown():
    out = json.dumps({"response": "done", "stats": {"models": {"gemini-3.1-pro": {
        "tokens": {"prompt": 1000, "candidates": 50, "total": 1080, "cached": 600, "thoughts": 30}}}}})
    m = parse_metrics(out)
    assert m["tokens"] == 1080
    assert (m["tokens_in"], m["tokens_cached"], m["tokens_out"]) == (1000, 600, 80)


def test_no_breakdown_when_only_a_total():
    assert parse_metrics(json.dumps({"tokens": 50})) == {"tokens": 50}


def test_agent_stdout_from_log():
    stdout = '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1}}'
    log = ("===== setup install\n$ pip install\n# exit=0 timed_out=False duration=1.0s\n--- stdout\n"
           "===== agent fake in pip output\n--- stderr\n\n"
           + format_run("agent codex", RunResult("codex exec", 0, stdout, "warn\n--- stdout\n", 3.0, False))
           + "===== captured patch: 0 bytes\n")
    log = log.replace("===== agent fake in pip output\n", "")
    assert agent_stdout(log) == stdout  # stderr's own "--- stdout" line doesn't matter
    assert agent_stdout("no agent here") is None


# ---------------------------------------------------------------- estimate math


def test_estimate_cost_prices_cached_part_separately():
    # 1M input of which 0.8M cached, 0.1M output
    assert report.estimate_cost(PRICE, 1_000_000, 800_000, 100_000) == pytest.approx(0.2 + 0.04 + 0.5)
    # cached_input defaulting to input: same as no cache
    flat = AgentConfig(name="a", price={"input": 1, "output": 5}).price
    assert report.estimate_cost(flat, 1_000_000, 800_000, 0) == pytest.approx(1.0)


def test_estimate_from_claude_semantics():
    """A Claude-shaped usage goes through the same tokens_in/tokens_cached, so its
    estimate prices the cache reads at cached_input, not twice."""
    m = parse_metrics(json.dumps({"type": "result", "usage": {
        "input_tokens": 100_000, "cache_creation_input_tokens": 100_000, "cache_read_input_tokens": 800_000,
        "output_tokens": 10_000}}))
    est = report.estimate_cost(PRICE, m["tokens_in"], m["tokens_cached"], m["tokens_out"])
    assert est == pytest.approx(0.2 * 1.0 + 0.8 * 0.05 + 0.01 * 5.0)


# ---------------------------------------------------------------- report


def _setup_state(results: list[Result], logs: dict[str, str] | None = None) -> None:
    RepoMeta(repo="toy", source="toy", path="/tmp/toy", branch="main", newest_commit="a" * 40,
             oldest_commit="b" * 40, commits_scanned=3, candidates=3).save()
    for n in (1, 2, 3):
        Task(task_id=f"toy__{n:08d}", repo="toy", base_commit=f"{n:040d}", fix_commit=f"{n + 1:040d}",
             fix_date=f"2026-0{n}-15T12:00:00+00:00", statement=f"Fix {n}", status=STATUS_VALID,
             fail_to_pass=["t::x"]).save()
    d = runs_dir() / RUN
    (d / "logs").mkdir(parents=True, exist_ok=True)
    for r in results:
        name = run_artifact_name(r.task_id, r.agent)
        r.log_path = f"logs/{name}.log"
        (d / r.log_path).write_text((logs or {}).get(name, ""))
    (d / "results.jsonl").write_text("".join(r.to_json() + "\n" for r in results))


def R(n: int, agent: str, **kw) -> Result:
    kw.setdefault("f2p_total", 1)
    return Result(run_id=RUN, task_id=f"toy__{n:08d}", agent=agent, **kw)


@pytest.fixture
def priced(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _setup_state([
        R(1, "codex", resolved=True, f2p_passed=1, tokens=1_100_000, tokens_in=1_000_000, tokens_cached=800_000,
          tokens_out=100_000),
        R(2, "codex", tokens=1_100_000, tokens_in=1_000_000, tokens_cached=800_000, tokens_out=100_000),
        R(1, "claude", resolved=True, f2p_passed=1, cost_usd=0.5, tokens=3000, tokens_in=2900, tokens_cached=2000,
          tokens_out=100),
        R(1, "mixed", cost_usd=1.0, tokens=10),
        R(2, "mixed", tokens=1_000_000, tokens_in=1_000_000, tokens_cached=0, tokens_out=0),
        R(3, "mixed", tokens=7),  # no breakdown, no cost: unknown
    ])
    agents = {"codex": AgentConfig(name="codex", cmd="x", price=PRICE),
              "claude": AgentConfig(name="claude", cmd="x", price=PRICE),
              "mixed": AgentConfig(name="mixed", cmd="x", price={"input": 1, "output": 1})}
    files, ctx = report.generate(tmp_path / "out", config=Config(agents=agents))
    return files, ctx


def test_report_marks_estimates(priced):
    (md, html), ctx = priced
    rows = {r.agent: r for r in ctx["scoreboard"]}
    assert rows["codex"].cost == "~$1.48 est." and rows["codex"].cost_usd == pytest.approx(1.48)
    assert rows["claude"].cost == "$0.50"  # reported cost wins over the price
    assert rows["mixed"].cost == "~$2.00 (1 of 2 est.) (2 of 3 known)"
    text = md.read_text()
    assert "\\~$1.48 est." in text and "$0.50 |" in text
    assert "estimated from tokens at the agent's `price`" in text
    assert "mixed: some tasks' costs were reported by the agent and the rest estimated" in text
    page = html.read_text()
    assert "~$1.48 est." in page and "estimated from tokens at the agent&#39;s <code>price</code>" in page


def test_json_summary_carries_estimate(priced):
    _, ctx = priced
    s = report.summary_dict(ctx)["agents"]
    assert s["codex"]["cost_usd"] == pytest.approx(1.48) and s["codex"]["cost_estimated"] is True
    assert s["codex"]["cost_estimated_count"] == 2 and s["codex"]["cost_known"] == 2
    assert (s["codex"]["tokens"], s["codex"]["tokens_in"], s["codex"]["tokens_cached"],
            s["codex"]["tokens_out"]) == (2_200_000, 2_000_000, 1_600_000, 200_000)
    assert s["claude"]["cost_usd"] == 0.5 and s["claude"]["cost_estimated"] is False
    assert s["mixed"]["cost_usd"] == pytest.approx(2.0) and s["mixed"]["cost_estimated"] is True
    assert s["mixed"]["cost_estimated_usd"] == pytest.approx(1.0) and s["mixed"]["cost_known"] == 2


def test_no_price_no_estimate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _setup_state([R(1, "codex", tokens=110, tokens_in=100, tokens_cached=0, tokens_out=10)])
    (md, _), ctx = report.generate(tmp_path / "out", config=Config(agents={"codex": AgentConfig(name="codex")}))
    assert ctx["scoreboard"][0].cost == "n/a" and not ctx["cost_note"]
    assert "~$" not in md.read_text() and "est.)" not in md.read_text()


def test_hints_entrant_shares_the_price(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _setup_state([R(1, "codex+hints", tokens=1_000_000, tokens_in=1_000_000, tokens_cached=0, tokens_out=0)])
    _, ctx = report.generate(tmp_path / "out", config=Config(agents={"codex": AgentConfig(name="codex", price=PRICE)}))
    assert ctx["scoreboard"][0].cost == "~$1.00 est."


def test_old_results_without_breakdown_load_and_recover_from_log(tmp_path, monkeypatch):
    """results.jsonl written before 0.1.1 has only `tokens`; the breakdown comes
    back from the agent's stdout in its log, if it adds up to the recorded total."""
    monkeypatch.chdir(tmp_path)
    codex_out = "\n".join(json.dumps(e) for e in [
        {"type": "turn.completed", "usage": {"input_tokens": 600_000, "cached_input_tokens": 400_000,
                                             "output_tokens": 50_000}},
        {"type": "turn.completed", "usage": {"input_tokens": 400_000, "cached_input_tokens": 400_000,
                                             "output_tokens": 50_000}},
    ])
    log = ("===== setup install\n$ pip install -e .\n# exit=0 timed_out=False duration=1.0s\n--- stdout\nok\n"
           "--- stderr\n\n===== captured patch: 0 bytes; flags: none\n"
           + format_run("agent codex", RunResult("codex exec ...", 0, codex_out, "", 30.0, False)))
    old = {"run_id": RUN, "task_id": "toy__00000001", "agent": "codex", "resolved": False, "f2p_passed": 0,
           "f2p_total": 1, "p2p_passed": 0, "p2p_total": 0, "model_patch": "", "duration_s": 30.0,
           "timed_out": False, "exit_code": 0, "cost_usd": None, "tokens": 1_100_000, "error": None,
           "turns": 2, "flags": [], "log_path": None, "patch_path": None, "sandbox": "docker"}
    old2 = dict(old, task_id="toy__00000002", tokens=999)  # log doesn't add up to it: not trusted
    _setup_state([], {})
    d = runs_dir() / RUN
    for o in (old, old2):
        name = run_artifact_name(o["task_id"], "codex")
        o["log_path"] = f"logs/{name}.log"
        (d / o["log_path"]).write_text(log)
    (d / "results.jsonl").write_text(json.dumps(old) + "\n" + json.dumps(old2) + "\n")

    loaded = load_results(d)
    assert len(loaded) == 2 and loaded[0].tokens == 1_100_000 and loaded[0].tokens_in is None
    _, ctx = report.generate(tmp_path / "out", config=Config(agents={"codex": AgentConfig(name="codex", price=PRICE)}))
    row = ctx["scoreboard"][0]
    # 1M in, 0.8M cached, 0.1M out at PRICE = 0.2 + 0.04 + 0.5
    assert row.cost == "~$0.74 est. (1 of 2 known)" and row.cost_usd == pytest.approx(0.74)
    assert (row.tokens_in, row.tokens_cached, row.tokens_out) == (1_000_000, 800_000, 100_000)
