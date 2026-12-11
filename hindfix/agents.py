"""Agents: built-in `noop` and `oracle`, and shell-command agents from config.

An agent gets a prepared workspace (history-free repo at the base commit,
dependencies installed, prompt written to ws.prompt_file) and edits files in
ws.workspace. It does not commit; evaluate.py captures the diff afterwards.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any

from .models import PYTHON, AgentConfig, Config, LanguageProfile, Task, agent_statement, read_home_files
from .sandbox import Inject, RunResult, Sandbox, Workspace, write_fresh

PROMPT_TEMPLATE = """You are in a {language} repository at {workspace}. A bug has been reported:
---
{statement}
---
Fix the bug by editing the source code. Do not edit or add tests. Do not
commit. Stop when the fix is complete."""


def render_prompt(task: Task, ws: Workspace, profile: LanguageProfile = PYTHON) -> str:
    return PROMPT_TEMPLATE.format(language=profile.display or profile.name, workspace=ws.agent_path,
                                  statement=agent_statement(task))


@dataclass
class AgentOutcome:
    exit_code: int | None = 0
    timed_out: bool = False
    duration_s: float = 0.0
    log: str = ""  # combined stdout/stderr of setup and the agent command
    cost_usd: float | None = None
    tokens: int | None = None
    tokens_in: int | None = None  # see Result.tokens_in
    tokens_cached: int | None = None
    tokens_out: int | None = None
    turns: int | None = None
    error: str | None = None
    steps: list[RunResult] = field(default_factory=list)


def format_run(label: str, r: RunResult) -> str:
    return (
        f"===== {label}\n$ {r.cmd}\n# exit={r.exit_code} timed_out={r.timed_out} duration={r.duration_s:.1f}s\n"
        f"--- stdout\n{r.stdout}\n--- stderr\n{r.stderr}\n"
    )


class Agent:
    name: str = ""
    # Network while it works (docker backend, network = "allowlist"): these
    # hosts, None for [sandbox] agent_hosts; plus the package registries if
    # `registries`. Built-in agents need none.
    allow_hosts: tuple[str, ...] | list[str] | None = ()
    registries: bool = False
    # Credentials the proxy holds for it (docker allowlist); None: nothing injected.
    inject: Inject | None = None

    def act(self, sb: Sandbox, ws: Workspace, task: Task) -> AgentOutcome:
        raise NotImplementedError

    def home_files(self) -> dict[str, bytes]:
        """Files to put in the agent's temp HOME before it starts: {path
        relative to HOME: bytes}, read from the host on each call."""
        return {}


class NoopAgent(Agent):
    """Changes nothing. Must score 0%."""

    name = "noop"

    def act(self, sb: Sandbox, ws: Workspace, task: Task) -> AgentOutcome:
        return AgentOutcome(log="noop: no changes\n")


class OracleAgent(Agent):
    """Applies the gold patch. Must score 100%."""

    name = "oracle"

    def act(self, sb: Sandbox, ws: Workspace, task: Task) -> AgentOutcome:
        patch = ws.task_dir / "gold.patch"
        write_fresh(patch, task.gold_patch.encode())
        r = sb.run(f"git apply --whitespace=nowarn {shlex.quote(str(patch))}", ws.workspace, sb.env(ws), timeout=120)
        return AgentOutcome(
            exit_code=r.exit_code,
            timed_out=r.timed_out,
            duration_s=r.duration_s,
            log=format_run("oracle: git apply gold patch", r),
            error=None if r.exit_code == 0 else "gold patch did not apply",
            steps=[r],
        )


class ShellAgent(Agent):
    """Any agent invoked as a shell command, configured in hindfix.toml.

    Runs each `setup` command, then `cmd`, with cwd = ws.workspace and the env
    built by the sandbox (only the variables named in `env`, plus
    HINDFIX_WORKSPACE and HINDFIX_PROMPT_FILE). `timeout_s` bounds the whole
    agent (setup included)."""

    def __init__(self, cfg: AgentConfig):
        self.cfg = cfg
        self.name = cfg.name
        self.allow_hosts, self.registries = cfg.allow_hosts, cfg.registries
        names = cfg.injected_names
        self.inject = Inject(names, list(cfg.inject_hosts or ()), list(cfg.inject_endpoints or ())) if names else None

    def home_files(self) -> dict[str, bytes]:
        return read_home_files(self.cfg)  # raises ValueError naming the missing/unreadable file

    def act(self, sb: Sandbox, ws: Workspace, task: Task) -> AgentOutcome:
        # env entries: "NAME" copies NAME from the host if set; "NAME=value" sets it.
        # Injected names get the placeholder the sandbox made for them (sb.env).
        names = list(dict.fromkeys([e for e in self.cfg.env if "=" not in e]
                                   + (self.inject.names if self.inject else [])))
        fixed = dict(e.split("=", 1) for e in self.cfg.env if "=" in e)
        env = sb.env(ws, passthrough=names, home=self.cfg.home, extra=fixed)
        out = AgentOutcome()
        budget = float(self.cfg.timeout_s)
        logs: list[str] = []
        # setup already ran at image build time on backends that bake it
        for i, cmd in enumerate(() if sb.bakes_setup else self.cfg.setup):
            r = sb.run(cmd, ws.workspace, env, timeout=max(budget, 1))
            budget -= r.duration_s
            out.steps.append(r)
            logs.append(format_run(f"setup {i + 1}", r))
            if r.timed_out or r.exit_code != 0:
                out.exit_code, out.timed_out = r.exit_code, r.timed_out
                out.error = "setup timed out" if r.timed_out else f"setup command {i + 1} exited {r.exit_code}"
                out.duration_s = sum(s.duration_s for s in out.steps)
                out.log = "".join(logs)
                return out
        r = sb.run(self.cfg.cmd, ws.workspace, env, timeout=max(budget, 1))
        out.steps.append(r)
        logs.append(format_run(f"agent {self.name}", r))
        out.exit_code, out.timed_out = r.exit_code, r.timed_out
        out.duration_s = sum(s.duration_s for s in out.steps)
        out.log = "".join(logs)
        m = parse_metrics(r.stdout)
        out.cost_usd, out.tokens, out.turns = m.get("cost_usd"), m.get("tokens"), m.get("turns")
        out.tokens_in, out.tokens_cached, out.tokens_out = m.get("tokens_in"), m.get("tokens_cached"), m.get("tokens_out")
        if r.timed_out:
            out.error = None  # recorded as timed_out, not an error
        elif r.exit_code == 127:
            out.error = "agent command not found (exit 127)" + (
                ": on the docker backend, install it with the agent's docker_setup" if sb.bakes_setup else "")
        elif r.exit_code != 0:
            out.error = f"agent exited {r.exit_code}"
        if m.get("is_error"):
            out.error = out.error or f"agent reported error: {m.get('subtype') or 'unknown'}"
        return out


# ---------------------------------------------------------------- metrics


def _json_objects(text: str) -> list[dict[str, Any]]:
    """The whole text as one JSON object, else every line that is one (stream-json)."""
    text = text.strip()
    if not text:
        return []
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return [obj]
        if isinstance(obj, list):
            return [o for o in obj if isinstance(o, dict)]
    except ValueError:
        pass
    objs = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if isinstance(o, dict):
                objs.append(o)
    return objs


def _ints(d: dict, *keys: str) -> list[int]:
    """The int values of `keys` in d (missing or non-int count as 0)."""
    return [v if isinstance(v := d.get(k, 0), int) and not isinstance(v, bool) else 0 for k in keys]


def _breakdown(m: dict[str, Any], tokens_in: int, tokens_cached: int, tokens_out: int) -> None:
    """Record a token breakdown (see Result.tokens_in) if it is consistent."""
    if 0 <= tokens_cached <= tokens_in and tokens_out >= 0:
        m["tokens_in"], m["tokens_cached"], m["tokens_out"] = tokens_in, tokens_cached, tokens_out


def parse_metrics(stdout: str) -> dict[str, Any]:
    """Best effort cost/tokens/turns from an agent's JSON output, plus a token
    breakdown (tokens_in incl. cached reads, tokens_cached, tokens_out incl.
    reasoning) where the agent reports one. Never raises; missing values are
    simply absent."""
    try:
        objs = _json_objects(stdout)
        # prefer a final "result" object (claude -p json / stream-json)
        result = next((o for o in reversed(objs) if o.get("type") == "result"), objs[-1] if objs else {})
        m: dict[str, Any] = {}
        # codex exec --json: no result object; one turn.completed event per turn
        # with usage {input_tokens, cached_input_tokens, cache_write_input_tokens,
        # output_tokens, reasoning_output_tokens}. cached/cache-write/reasoning
        # counts are subsets of input/output, so not added again.
        turns = [o for o in objs if o.get("type") == "turn.completed" and isinstance(o.get("usage"), dict)]
        if turns and result.get("type") != "result":
            m["turns"] = len(turns)
            tin, tcached, tout = (sum(col) for col in zip(*(
                _ints(t["usage"], "input_tokens", "cached_input_tokens", "output_tokens") for t in turns)))
            m["tokens"] = tin + tout
            _breakdown(m, tin, tcached, tout)
            return m
        for key in ("total_cost_usd", "cost_usd", "cost"):
            if isinstance(result.get(key), (int, float)):
                m["cost_usd"] = float(result[key])
                break
        for key in ("num_turns", "turns"):
            if isinstance(result.get(key), int):
                m["turns"] = result[key]
                break
        usage = result.get("usage")
        model_usage = result.get("modelUsage")  # claude: per model, includes subagents
        stats = result.get("stats")
        if isinstance(model_usage, dict) and model_usage:
            per = [v for v in model_usage.values() if isinstance(v, dict)]
            # claude's inputTokens EXCLUDE cache reads and cache writes
            fresh, read, write, out = (sum(col) for col in zip(*(
                _ints(v, "inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")
                for v in per))) if per else (0, 0, 0, 0)
            m["tokens"] = fresh + read + write + out
            if per:
                _breakdown(m, fresh + read + write, read, out)
            m["models"] = sorted(model_usage)
        elif isinstance(usage, dict):
            parts = [v for k, v in usage.items() if k.endswith("_tokens") and isinstance(v, int)]
            if parts:
                m["tokens"] = sum(parts)
            if isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int):
                # claude's usage: input_tokens EXCLUDES cache reads and cache creations
                fresh, read, write, out = _ints(usage, "input_tokens", "cache_read_input_tokens",
                                                "cache_creation_input_tokens", "output_tokens")
                _breakdown(m, fresh + read + write, read, out)
        elif isinstance(stats, dict) and isinstance(stats.get("total_tokens"), int):
            # gemini --output-format stream-json: result event, stats {total_tokens,
            # input_tokens, output_tokens, cached}; cached is part of input_tokens.
            # Thinking/tool tokens are in the total only: count them as output.
            m["tokens"] = stats["total_tokens"]
            if isinstance(stats.get("input_tokens"), int) and isinstance(stats.get("output_tokens"), int):
                tin, tcached, tout = _ints(stats, "input_tokens", "cached", "output_tokens")
                _breakdown(m, tin, tcached, max(tout, stats["total_tokens"] - tin))
            if isinstance(stats.get("models"), dict):
                m["models"] = sorted(stats["models"])
        elif isinstance(stats, dict) and isinstance(stats.get("models"), dict) and stats["models"]:
            # gemini --output-format json: stats.models.<name>.tokens {prompt (incl.
            # cached), cached, candidates, thoughts, tool, total}
            per = [v["tokens"] for v in stats["models"].values()
                   if isinstance(v, dict) and isinstance(v.get("tokens"), dict)]
            if per:
                total, prompt, cached = (sum(col) for col in zip(*(_ints(t, "total", "prompt", "cached") for t in per)))
                m["tokens"] = total
                _breakdown(m, prompt, cached, total - prompt)
            m["models"] = sorted(stats["models"])
        elif isinstance(result.get("tokens"), int):
            m["tokens"] = result["tokens"]
        if "is_error" in result:
            m["is_error"] = bool(result["is_error"])
            m["subtype"] = result.get("subtype")
        return m
    except Exception:  # noqa: BLE001 - metrics must never fail a run
        return {}


def agent_stdout(log: str) -> str | None:
    """The agent command's stdout from a run log (logs/<task>__<agent>.log,
    written with format_run): the "===== agent <name>" section's text between
    "--- stdout" and "--- stderr". None when the log has no agent section.
    Lets the report recover a token breakdown for results recorded before
    hindfix kept one."""
    head = re.search(r"^===== agent .*$", log, re.MULTILINE)  # the first one: setup and install come before it
    if not head:
        return None
    start = log.find("\n--- stdout\n", head.end())
    if start < 0:
        return None
    start += len("\n--- stdout\n")
    end = log.find("\n--- stderr\n", start)  # JSON output never holds this line
    return log[start:end if end >= 0 else len(log)]


# ---------------------------------------------------------------- registry

BUILTIN: dict[str, type[Agent]] = {"noop": NoopAgent, "oracle": OracleAgent}


def get_agent(name: str, config: Config) -> Agent:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ValueError(f"agent name {name!r}: use letters, digits, ., _ and - only")
    if name in BUILTIN:
        return BUILTIN[name]()
    if name in config.agents:
        cfg = config.agents[name]
        if not cfg.cmd.strip():
            raise ValueError(f"agent {name!r} has no cmd in hindfix.toml")
        return ShellAgent(cfg)
    known = sorted({*BUILTIN, *config.agents})
    raise ValueError(f"unknown agent {name!r}; known: {', '.join(known)}")
