"""Report stage: turn task files and run results into report.md and report.html.

Reads .hindfix/meta.json, .hindfix/tasks/*.json and every .hindfix/runs/<run_id>/
in chronological order. For each (task, agent) pair the latest result wins.
Only valid tasks with at least one result appear in the per-task table.
"""
from __future__ import annotations

import json
import os
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path

import jinja2
from markupsafe import Markup, escape

from .agents import agent_stdout, parse_metrics
from .models import (
    STATUS_REJECTED,
    STATUS_VALID,
    Config,
    RepoMeta,
    Result,
    Task,
    load_config,
    load_results,
    load_tasks,
    runs_dir,
    state_dir,
)

UNKNOWN = "unknown"
NOT_RUN = "—"

CAVEATS = [
    (
        "Statement leakage",
        "Task statements come from commit messages, which can describe the fix itself.",
    ),
    (
        "Memorised fixes",
        "Public repositories may be in a model's training data. Fix dates are shown; "
        "use `--since` to restrict mining to recent commits, or give each agent a `cutoff` in hindfix.toml "
        "to split its score at the model's training cutoff (and `report --after-cutoff` to score only newer fixes).",
    ),
    (
        "Agents editing tests",
        "Harmless: test files and test-harness files (conftest.py, pytest.ini, sitecustomize.py and the like) "
        "are dropped from the model patch, and evaluation restores the fix commit's tests after install. "
        "Edits to packaging config are kept but flagged on the task.",
    ),
    (
        "Costs",
        "Costs reported by agents running on a subscription login are notional.",
    ),
]


SANDBOX_LOCAL = (
    "The local backend does not confine filesystem or network access: agents run as the invoking user. "
    "An agent that goes looking can find the hindfix process's directory, which holds the task files and "
    "the real fix. Leftover agent processes are killed before scoring. Treat local scores of agents you "
    "don't trust as unverified; run them with `--sandbox docker`."
)
SANDBOX_DOCKER = (
    "Agents ran in a container per task, with no capabilities, seeing only the workspace, the prompt, its "
    "venv and a throwaway HOME: not the host, not hindfix's task files or the real fix. With the default "
    "`network = \"allowlist\"` an agent reaches only its own API hosts while it works (registries only "
    "while installing, nothing during tests); with `network = \"bridge\"` it can reach anything, such as a "
    "public repository's later history. The agent's own source changes run inside the test process, as "
    "they must, so a patch that tampers with test reporting is possible in principle; patches are kept for "
    "inspection."
)
SANDBOX_GVISOR = (
    "Containers marked gVisor ran on gVisor's user-space kernel (`[sandbox] runtime = \"gvisor\"`), so a "
    "Linux kernel exploit would have had to break gVisor first; the others shared the Docker VM's kernel."
)
RUNTIME_LABELS = {"default": "Docker's default (runc)", "gvisor": "gVisor (runsc)"}


def _is_builtin(agent: str) -> bool:
    """oracle and noop, also as oracle+hints / noop+hints."""
    return agent.split("+", 1)[0] in BUILTIN_AGENTS


def _local_warning(history: dict) -> str:
    """Header warning when any agent under test (not oracle/noop) has a result
    in the report that ran on the local backend; "" otherwise. Results written
    before the sandbox field existed read as local."""
    local = sorted({r.agent for hits in history.values() for _, r in hits
                    if r.sandbox != "docker" and not _is_builtin(r.agent)})
    if not local:
        return ""
    it = "it" if len(local) == 1 else "they"
    return (f"{', '.join(local)} ran on the local backend, NOT sandboxed: as the invoking user, with access "
            f"to the whole disk, so {it} could have read the answer files (.hindfix/tasks hold the real fixes). "
            "Treat these scores as unverified; rerun on the docker backend.")


def _agent_runtimes(latest: dict) -> dict[str, list[str]]:
    """Agent -> the container runtimes its reported (latest) docker results ran
    on. Agents under test only; local results have no container runtime."""
    out: dict[str, set[str]] = {}
    for (_, agent), (_, r) in latest.items():  # values: (run_id, Result)
        if r.sandbox == "docker" and not _is_builtin(agent):
            out.setdefault(agent, set()).add(r.runtime or "default")
    return {a: sorted(v) for a, v in sorted(out.items())}


def _runtime_line(by_agent: dict[str, list[str]]) -> str:
    """One line for the report header: which container runtime the agents ran on."""
    if not by_agent:
        return ""
    kinds = {tuple(v) for v in by_agent.values()}
    if len(kinds) == 1 and len(next(iter(kinds))) == 1:
        return f"{RUNTIME_LABELS.get(next(iter(kinds))[0], next(iter(kinds))[0])} for all agents"
    parts = []
    for a, v in by_agent.items():
        parts.append(f"{a}: " + (" and ".join(RUNTIME_LABELS.get(x, x) for x in v) + " (mixed)"
                                 if len(v) > 1 else RUNTIME_LABELS.get(v[0], v[0])))
    return "; ".join(parts)


def _with_sandbox_caveat(caveats: list, backends: set[str], gvisor: bool = False) -> list:
    if backends == {"docker"}:
        text = SANDBOX_DOCKER + (" " + SANDBOX_GVISOR if gvisor else "")
    elif "docker" in backends:
        text = ("Mixed runs. " + SANDBOX_DOCKER + (" " + SANDBOX_GVISOR if gvisor else "")
                + " Some results ran on the local backend: " + SANDBOX_LOCAL)
    else:
        text = SANDBOX_LOCAL
    return [*caveats, ("Sandbox", text)]


# ---------------------------------------------------------------- data model


@dataclass
class Link:
    label: str
    href: str


@dataclass
class Cell:
    status: str  # pass | fail | timeout | error | none
    label: str  # text shown
    detail: str = ""  # e.g. "f2p 1/1 · p2p 3/3 · 12.3s"
    links: list[Link] = field(default_factory=list)
    mixed: bool = False  # repeated attempts disagreed (some passed, some didn't)
    unverified: bool = False  # a pass on a task whose tests are weak


@dataclass
class TaskRow:
    task_id: str
    fix_date: str
    statement: str  # first line, for display
    cells: list[Cell]
    strength: str = ""  # test strength, e.g. "9/10", or "–" (only filled when the report has a strength section)
    strength_class: str = ""  # strong | weak | unmeasured


@dataclass
class AgentRow:
    agent: str
    resolved: int
    total: int
    resolved_str: str
    median_duration: str
    timeouts: int
    errors: int
    cost: str
    tokens: str
    tests_fixed: str = ""  # fail_to_pass tests passed across tasks, e.g. "167/192 (87%)"
    pass_rate: str = ""  # every attempt counted, e.g. "15/20 (75%)"
    per_run: str = ""  # each run's own score, oldest first, e.g. "7/10 · 9/10"
    full_runs: list[str] = field(default_factory=list)  # scores of the largest runs only (for the headline)
    runs: int = 0  # runs with at least one result for this agent
    pct: float = 0.0  # resolved share 0-100, for the bar width
    cost_usd: float | None = None  # sum of the known costs (reported + estimated); None when no result has one
    cost_known: int = 0  # results with a known cost, reported or estimated
    cost_estimated: int = 0  # of those, estimated from tokens at the agent's `price`
    cost_estimated_usd: float | None = None  # the estimated part of cost_usd
    # token breakdown totals (results that have one; see Result.tokens_in); None when none has
    tokens_total: int | None = None
    tokens_in: int | None = None
    tokens_cached: int | None = None
    tokens_out: int | None = None
    median_s: float | None = None  # median duration in seconds, None without results
    builtin: bool = False  # oracle/noop: calibration, not contestants


@dataclass
class CutoffRow:
    """One agent's score split at its training cutoff (latest result per task)."""

    agent: str
    cutoff: str
    before: str  # fixes dated on or before the cutoff: the model may have seen them
    after: str  # fixes dated after the cutoff
    before_n: int
    after_n: int
    unknown: int  # tasks without a usable fix date: on neither side
    warn: bool  # most dated tasks predate the cutoff


@dataclass
class StrengthRow:
    """One agent's score on all tasks vs on strong-test tasks only (latest result per task)."""

    agent: str
    all_tasks: str
    strong_only: str
    unverified: str  # passes on weak tasks, e.g. "2 of 5 passes"; "–" for oracle/noop
    builtin: bool = False


STRONG, WEAK, UNMEASURED = "strong", "weak", "unmeasured"
DEFAULT_WEAK_BELOW = 0.8
NO_STRENGTH = "–"


def check_weak_below(value: float) -> float:
    """A fraction from 0 to 1, or ValueError."""
    if not (0 <= value <= 1):  # also false for nan
        raise ValueError(f"must be a fraction from 0 to 1, such as 0.8 (got {value})")
    return value


def classify_strength(ts: dict | None, weak_below: float = DEFAULT_WEAK_BELOW) -> str:
    """strong: caught/total >= weak_below; weak: below it; unmeasured: no score, total 0, or an error."""
    if not ts or ts.get("error"):
        return UNMEASURED
    caught, total = ts.get("caught"), ts.get("total")
    if not isinstance(caught, int) or not isinstance(total, int) or total <= 0:
        return UNMEASURED
    # exact arithmetic: 7/10 must count as exactly 0.7
    return STRONG if Fraction(caught, total) >= Fraction(str(weak_below)) else WEAK


def _strength_label(ts: dict | None, cls: str) -> str:
    return NO_STRENGTH if cls == UNMEASURED else f"{ts['caught']}/{ts['total']}"


def _strength_rows(agents: list[str], latest: dict, classes: dict[str, str]) -> list[StrengthRow]:
    rows = []
    for a in agents:
        mine = [(classes.get(tid, UNMEASURED), r) for (tid, ag), (_, r) in latest.items() if ag == a]
        passes = [c for c, r in mine if status_of(r) == "pass"]
        builtin = a in BUILTIN_AGENTS
        rows.append(StrengthRow(
            agent=a,
            all_tasks=_score([r for _, r in mine]),
            strong_only=_score([r for c, r in mine if c == STRONG]),
            unverified=NO_STRENGTH if builtin else f"{passes.count(WEAK)} of {len(passes)} passes",
            builtin=builtin,
        ))
    return rows


def _drop_weak_text(f: dict | None, weak_below: float) -> str:
    if f is None:
        return ""
    if not f["measured"]:
        return (f"Filter --drop-weak is on, but no task has a test-strength score (run `hindfix strength`), "
                f"so nothing was dropped: {f['before']} tasks scored.")
    return (f"Filter --drop-weak is on: {f['dropped']} of {f['before']} tasks dropped for weak tests "
            f"(fewer than {weak_below:g} of the broken variants caught); {f['before'] - f['dropped']} remain, "
            "including tasks without a strength score.")


def fraction(n: int, d: int) -> str:
    """Always "n/d (p%)"; percent rounded to the nearest integer."""
    pct = round(100 * n / d) if d else 0
    return f"{n}/{d} ({pct}%)"


def status_of(r: Result) -> str:
    if r.timed_out:
        return "timeout"
    if r.error:
        return "error"
    return "pass" if r.resolved else "fail"


def _known_sum(values: list[float | int | None], fmt) -> str:
    known = [v for v in values if v is not None]
    if not known:
        return "n/a"
    s = fmt(sum(known))
    if len(known) < len(values):
        s += f" ({len(known)} of {len(values)} known)"
    return s


def _price_of(agent: str, prices: dict[str, dict]) -> dict | None:
    """An agent's `price`; "claude+hints" runs the claude agent, so it shares claude's."""
    return prices.get(agent) or prices.get(agent.split("+", 1)[0]) if agent else None


def _breakdown(run_dir: Path, r: Result) -> tuple[int, int, int] | None:
    """(tokens_in, tokens_cached, tokens_out) of a result. Results recorded
    before hindfix kept a breakdown have only `tokens`: re-parse the agent's
    stdout from its log, and trust it only if it adds up to the recorded total."""
    if None not in (r.tokens_in, r.tokens_cached, r.tokens_out):
        return r.tokens_in, r.tokens_cached, r.tokens_out
    if r.tokens is None or not r.log_path or _is_builtin(r.agent):
        return None
    try:
        log = (run_dir / r.log_path).read_text(errors="replace")
    except OSError:
        return None
    out = agent_stdout(log)
    m = parse_metrics(out) if out is not None else {}
    if m.get("tokens") != r.tokens or "tokens_in" not in m:
        return None
    return m["tokens_in"], m["tokens_cached"], m["tokens_out"]


def estimate_cost(price: dict, tokens_in: int, tokens_cached: int, tokens_out: int) -> float:
    """USD for a token breakdown at `price` (USD per million tokens): uncached
    input at input, cached reads at cached_input, output at output."""
    return ((tokens_in - tokens_cached) * price["input"] + tokens_cached * price["cached_input"]
            + tokens_out * price["output"]) / 1_000_000


def _costs(rs: list[tuple[Path, Result]], price: dict | None) -> dict:
    """An agent's cost and token totals: what it reported where it did, else an
    estimate from its token breakdown at `price`."""
    reported, estimated, breakdowns = [], [], []
    for run_dir, r in rs:
        b = _breakdown(run_dir, r)
        if b:
            breakdowns.append(b)
        if r.cost_usd is not None:
            reported.append(r.cost_usd)
        elif price and b:
            estimated.append(estimate_cost(price, *b))
    n, known = len(rs), len(reported) + len(estimated)
    total = sum(reported) + sum(estimated)
    if not known:
        text = "n/a"
    elif not estimated:
        text = f"${total:,.2f}"
    elif not reported:
        text = f"~${total:,.2f} est."
    else:
        text = f"~${total:,.2f} ({len(estimated)} of {known} est.)"
    if known and known < n:
        text += f" ({known} of {n} known)"
    sums = [sum(col) for col in zip(*breakdowns)] if breakdowns else [None, None, None]
    return {"cost": text, "cost_usd": round(total, 6) if known else None, "cost_known": known,
            "cost_estimated": len(estimated),
            "cost_estimated_usd": round(sum(estimated), 6) if estimated else None,
            "tokens_in": sums[0], "tokens_cached": sums[1], "tokens_out": sums[2],
            "mixed": bool(reported and estimated)}


COST_NOTE = ("~ / est.: estimated from tokens at the agent's `price` in hindfix.toml (USD per million "
             "tokens: uncached input, cached input, output), because the agent reported no cost. "
             "List prices; discounts, batch rates or a subscription are not taken into account.")


def _cost_note(rows: list[AgentRow], mixed: list[str]) -> str:
    if not any(r.cost_estimated for r in rows):
        return ""
    note = COST_NOTE
    if mixed:
        note += (f" {', '.join(mixed)}: some tasks' costs were reported by the agent and the rest estimated; "
                 "the total adds both.")
    return note


def _first_line(text: str, limit: int = 120) -> str:
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _fix_date(iso: str) -> str:
    return (iso or "")[:10] or UNKNOWN


def _fix_day(iso: str) -> str | None:
    """The fix commit's date as "YYYY-MM-DD", or None when missing or malformed."""
    day = (iso or "")[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        return None
    return day


def _cutoff_of(agent: str, cutoffs: dict[str, str]) -> str | None:
    """An agent's cutoff; "claude+hints" is the claude model, so it shares claude's."""
    if agent in cutoffs:
        return cutoffs[agent]
    if agent.endswith("+hints"):
        return cutoffs.get(agent[: -len("+hints")])
    return None


def _score(results: list[Result]) -> str:
    if not results:
        return "no tasks"
    return fraction(sum(status_of(r) == "pass" for r in results), len(results))


def _cutoff_rows(agents: list[str], latest: dict, tasks: dict[str, Task], cutoffs: dict[str, str]) -> list[CutoffRow]:
    rows = []
    for a in agents:
        cutoff = _cutoff_of(a, cutoffs)
        if cutoff is None:
            continue
        before, after, unknown = [], [], 0
        for (tid, ag), (_, r) in latest.items():
            if ag != a:
                continue
            day = _fix_day(tasks[tid].fix_date)
            if day is None:
                unknown += 1
            elif day <= cutoff:
                before.append(r)
            else:
                after.append(r)
        rows.append(CutoffRow(
            agent=a, cutoff=cutoff, before=_score(before), after=_score(after),
            before_n=len(before), after_n=len(after), unknown=unknown,
            warn=len(before) > len(after),
        ))
    return rows


# Where a task's description comes from (Task.statement_source, set by `describe`)
SOURCE_LABELS = {
    "issue+rewrite": "rewritten issue",
    "rewrite": "rewritten commit",
    "issue": "raw issue",
    "commit": "commit message",
}


SOURCES_LEDE = (
    "Each agent's score split by where the task description came from: the GitHub issue the fix links, "
    "rewritten by an AI to keep only the symptom; the commit message rewritten the same way when there is "
    "no issue (rewrites can be imperfect); the raw issue text (`describe --no-rewrite`; reporters often "
    "name the cause or the fix); or the commit message itself (often describes the fix). "
    "Set by `hindfix describe`; the built-in agents are left out."
)


@dataclass
class SourceRow:
    """One agent's score split by where the task description came from."""

    agent: str
    scores: list[str]  # one per source in ctx["sources"], "n/d (p%)" or "no tasks"


def _source_of(t: Task) -> str:
    return t.statement_source if t.prompt_statement and t.statement_source in SOURCE_LABELS else "commit"


def _source_rows(agents: list[str], latest: dict, tasks: dict[str, Task]) -> tuple[list[str], list[SourceRow]]:
    """(sources present, rows) when the reported tasks use more than one
    description source; otherwise ([], []), so reports without `describe` don't
    change. Built-in agents ignore the description and are left out."""
    present = {_source_of(tasks[tid]) for (tid, _) in latest}
    sources = [s for s in SOURCE_LABELS if s in present]
    if len(sources) < 2:
        return [], []
    rows = []
    for a in agents:
        if a in BUILTIN_AGENTS:
            continue
        by: dict[str, list[Result]] = {s: [] for s in sources}
        for (tid, ag), (_, r) in latest.items():
            if ag == a:
                by[_source_of(tasks[tid])].append(r)
        rows.append(SourceRow(a, [_score(by[s]) for s in sources]))
    return sources, rows


def _with_statement_caveat(caveats: list, tasks: list[Task]) -> list:
    """Once `describe` has run, say how many tasks still show the commit message."""
    counts = Counter(_source_of(t) for t in tasks)
    if not tasks or counts["commit"] == len(tasks):
        return caveats
    parts = ", ".join(f"{counts[s]} {SOURCE_LABELS[s]}" for s in SOURCE_LABELS if counts[s])
    text = (f"Task descriptions shown to agents: {parts}. Commit messages and raw issue text can describe "
            "the fix itself; AI rewrites remove that but can be imperfect.")
    return [(title, text if title == "Statement leakage" else body) for title, body in caveats]


def _cutoff_warning(c: CutoffRow) -> str:
    return (f"{c.agent}: {c.before_n} of {c.before_n + c.after_n} dated tasks were fixed on or before its "
            f"training cutoff ({c.cutoff}); its score may reflect memorised fixes.")


def _short(sha: str) -> str:
    return sha[:8] if sha else UNKNOWN


def collect_history() -> tuple[list[str], dict[tuple[str, str], list[tuple[Path, Result]]]]:
    """Run ids read (chronological) and every result per (task_id, agent), oldest first."""
    history: dict[tuple[str, str], list[tuple[Path, Result]]] = {}
    run_ids: list[str] = []
    rd = runs_dir()
    if not rd.exists():
        return run_ids, history
    for run_dir in sorted(p for p in rd.iterdir() if p.is_dir()):
        results = load_results(run_dir)
        if not results:
            continue
        run_ids.append(run_dir.name)
        for r in results:
            history.setdefault((r.task_id, r.agent), []).append((run_dir, r))
    return run_ids, history


def collect_latest() -> tuple[list[str], dict[tuple[str, str], tuple[Path, Result]]]:
    """Run ids read (chronological) and the latest result per (task_id, agent)."""
    run_ids, history = collect_history()
    return run_ids, {k: v[-1] for k, v in history.items()}


MAX_RUNS_SHOWN = 4


def _per_run(attempts: list[tuple[Path, Result]]) -> tuple[str, int, list[str]]:
    """For one agent: each run's own score ("7/10 · 9/10", oldest first, last
    MAX_RUNS_SHOWN runs), the number of runs, and the scores of the runs that
    covered the most tasks (partial reruns left out), oldest first."""
    by_run: dict[str, list[Result]] = {}
    for run_dir, r in attempts:
        by_run.setdefault(run_dir.name, []).append(r)
    runs = [(sum(status_of(r) == "pass" for r in rs), len(rs)) for _, rs in sorted(by_run.items())]
    scores = [f"{k}/{n}" for k, n in runs]
    shown = scores[-MAX_RUNS_SHOWN:]
    text = " · ".join(shown)
    if len(scores) > len(shown):
        text = f"… {text}"
    biggest = max((n for _, n in runs), default=0)
    full = [f"{k}/{n}" for k, n in runs if n == biggest]
    return text, len(scores), full


def _links(run_dir: Path, r: Result, out_dir: Path) -> list[Link]:
    links = []
    for label, rel in (("patch", r.patch_path), ("log", r.log_path)):
        if not rel:
            continue
        target = run_dir / rel
        if not target.is_file():
            continue
        href = os.path.relpath(target.resolve(), out_dir.resolve())
        links.append(Link(label, Path(href).as_posix()))
    return links


BUILTIN_AGENTS = ("oracle", "noop")


def _headline(rows: list[AgentRow]) -> str:
    """The finding, as the report's title."""
    contestants = [r for r in rows if not r.builtin]
    if contestants:
        best = contestants[0]
        head = f"{best.agent} resolved {best.resolved} of {best.total} tasks"
        if len(best.full_runs) > 1:
            head += f" (per run: {', '.join(best.full_runs[-MAX_RUNS_SHOWN:])})"
        if len(contestants) > 1:
            nxt = contestants[1]
            head += f", {nxt.agent} {nxt.resolved} of {nxt.total}"
        return head
    if rows:
        return "Harness check only: no agents under test yet"
    return "No runs yet"


def _harness_check(rows: list[AgentRow]) -> dict | None:
    """oracle must resolve everything and noop nothing, or the scores can't be trusted."""
    by = {r.agent: r for r in rows}
    checks = []
    if "oracle" in by:
        r = by["oracle"]
        checks.append(("oracle", r.resolved_str, r.resolved == r.total, "expected 100%"))
    if "noop" in by:
        r = by["noop"]
        checks.append(("noop", r.resolved_str, r.resolved == 0, "expected 0%"))
    if not checks:
        return None
    return {"ok": all(c[2] for c in checks), "checks": checks}


def build_context(out_dir: Path, cutoffs: dict[str, str] | None = None, after_cutoff: bool = False,
                  drop_weak: bool = False, weak_below: float = DEFAULT_WEAK_BELOW,
                  prices: dict[str, dict] | None = None) -> dict:
    """cutoffs: agent name -> training cutoff "YYYY-MM-DD". prices: agent name ->
    its `price`, to estimate costs agents don't report. after_cutoff: score
    only tasks fixed after every compared agent's cutoff. weak_below: tests that
    catch a smaller share of broken variants are weak. drop_weak: score only
    strong and unmeasured tasks (applied after after_cutoff)."""
    cutoffs = cutoffs or {}
    prices = prices or {}
    check_weak_below(weak_below)
    try:
        meta: RepoMeta | None = RepoMeta.load()
    except (FileNotFoundError, TypeError, ValueError):
        meta = None

    all_tasks = load_tasks()
    valid = [t for t in all_tasks if t.status == STATUS_VALID]
    rejected = [t for t in all_tasks if t.status == STATUS_REJECTED]
    reasons = Counter(t.reject_reason or UNKNOWN for t in rejected)
    pending = len(all_tasks) - len(valid) - len(rejected)

    run_ids, history = collect_history()
    valid_ids = {t.task_id for t in valid}
    history = {k: v for k, v in history.items() if k[0] in valid_ids}

    # --after-cutoff: keep only tasks fixed after the latest cutoff among the compared agents
    cutoff_filter = None
    if after_cutoff:
        compared = sorted({agent for _, agent in history})
        dated = {a: c for a in compared if (c := _cutoff_of(a, cutoffs))}
        ran = [t for t in valid if any((t.task_id, a) in history for a in compared)]
        cutoff_filter = {"threshold": None, "agents": [], "tasks_before": len(ran), "remaining": len(ran),
                         "undated": 0}
        if dated:
            threshold = max(dated.values())
            keep = {t.task_id for t in ran if (d := _fix_day(t.fix_date)) is not None and d > threshold}
            history = {k: v for k, v in history.items() if k[0] in keep}
            cutoff_filter.update(
                threshold=threshold,
                agents=sorted(a for a, c in dated.items() if c == threshold),
                remaining=len(keep),
                undated=sum(_fix_day(t.fix_date) is None for t in ran),
            )

    # --drop-weak: leave out tasks whose tests are weak (after any cutoff filter)
    classes = {t.task_id: classify_strength(t.test_strength, weak_below) for t in valid}
    weak_filter = None
    if drop_weak:
        ran_ids = {tid for tid, _ in history}
        weak_ids = {tid for tid in ran_ids if classes.get(tid) == WEAK}
        weak_filter = {"before": len(ran_ids), "dropped": len(weak_ids),
                       "measured": any(t.test_strength for t in valid if t.task_id in ran_ids)}
        history = {k: v for k, v in history.items() if k[0] not in weak_ids}

    latest = {k: v[-1] for k, v in history.items()}
    agent_runtimes = _agent_runtimes(latest)

    agents = sorted({agent for _, agent in latest})
    reported: list[Task] = [t for t in valid if any((t.task_id, a) in latest for a in agents)]

    # scoreboard
    rows: list[AgentRow] = []
    mixed_cost: list[str] = []  # agents with both reported and estimated costs
    for a in agents:
        rs = [r for (tid, ag), (_, r) in latest.items() if ag == a]
        costs = _costs([hit for (tid, ag), hit in latest.items() if ag == a], _price_of(a, prices))
        if costs["mixed"]:
            mixed_cost.append(a)
        statuses = [status_of(r) for r in rs]
        resolved = statuses.count("pass")
        attempts = [hit for (tid, ag), hits in history.items() if ag == a for hit in hits]
        per_run, runs, full_runs = _per_run(attempts)
        rows.append(
            AgentRow(
                agent=a,
                resolved=resolved,
                total=len(rs),
                resolved_str=fraction(resolved, len(rs)),
                tests_fixed=fraction(sum(r.f2p_passed for r in rs), sum(r.f2p_total for r in rs)),
                median_duration=f"{statistics.median(r.duration_s for r in rs):.1f}" if rs else NOT_RUN,
                timeouts=statuses.count("timeout"),
                errors=statuses.count("error"),
                cost=costs["cost"],
                tokens=_known_sum([r.tokens for r in rs], lambda v: f"{v:,}"),
                pct=round(100 * resolved / len(rs), 1) if rs else 0.0,
                cost_usd=costs["cost_usd"],
                cost_known=costs["cost_known"],
                cost_estimated=costs["cost_estimated"],
                cost_estimated_usd=costs["cost_estimated_usd"],
                tokens_total=(sum(t for r in rs if (t := r.tokens) is not None)
                              if any(r.tokens is not None for r in rs) else None),
                tokens_in=costs["tokens_in"],
                tokens_cached=costs["tokens_cached"],
                tokens_out=costs["tokens_out"],
                median_s=round(statistics.median(r.duration_s for r in rs), 1) if rs else None,
                builtin=a in BUILTIN_AGENTS,
                pass_rate=fraction(sum(status_of(r) == "pass" for _, r in attempts), len(attempts)),
                per_run=per_run,
                runs=runs,
                full_runs=full_runs,
            )
        )
    # contestants first (best first), then the calibration agents
    rows.sort(key=lambda r: (r.builtin, -r.pct, -r.resolved, r.agent))
    agent_order = [r.agent for r in rows]

    # per-task table
    task_rows: list[TaskRow] = []
    for t in reported:  # load_tasks: newest fix first
        cells = []
        for a in agent_order:
            hit = latest.get((t.task_id, a))
            if hit is None:
                cells.append(Cell("none", NOT_RUN))
                continue
            run_dir, r = hit
            st = status_of(r)
            detail = f"f2p {r.f2p_passed}/{r.f2p_total}"
            if r.p2p_total:
                detail += f" · p2p {r.p2p_passed}/{r.p2p_total}"
            detail += f" · {r.duration_s:.1f}s"
            if r.flags:
                detail += f" · flagged: {', '.join(r.flags)}"
            if st == "error" and r.error:
                detail += f" · {_first_line(r.error, 80)}"
            tries = history[(t.task_id, a)]
            label, mixed = st, False
            if len(tries) > 1:
                k = sum(status_of(x) == "pass" for _, x in tries)
                detail = f"passed {k} of {len(tries)} attempts · latest: {detail}"
                mixed = 0 < k < len(tries)
                label = f"{st} {k}/{len(tries)}"
            cells.append(Cell(st, label, detail, _links(run_dir, r, out_dir), mixed))
        task_rows.append(TaskRow(t.task_id, _fix_date(t.fix_date), _first_line(t.statement), cells))

    # test strength: only when some reported task has a score
    strength_rows: list[StrengthRow] = []
    strength_counts = None
    if reported and (any(t.test_strength for t in reported) or (weak_filter and weak_filter["dropped"])):
        counts = Counter(classes[t.task_id] for t in reported)
        strength_counts = {STRONG: counts[STRONG], WEAK: counts[WEAK], UNMEASURED: counts[UNMEASURED]}
        strength_rows = _strength_rows(agent_order, latest, classes)
        for t, row in zip(reported, task_rows):
            row.strength_class = classes[t.task_id]
            row.strength = _strength_label(t.test_strength, row.strength_class)
            for a, c in zip(agent_order, row.cells):
                if c.status == "pass" and row.strength_class == WEAK and a not in BUILTIN_AGENTS:
                    c.unverified = True

    cutoff_rows = _cutoff_rows(agent_order, latest, {t.task_id: t for t in valid}, cutoffs)
    sources, source_rows = _source_rows(agent_order, latest, {t.task_id: t for t in valid})
    empty_message = "No runs yet."
    if cutoff_filter and cutoff_filter["threshold"] and not cutoff_filter["remaining"]:
        empty_message = (f"No tasks left to score: none of the {cutoff_filter['tasks_before']} tasks run has a fix "
                         f"dated after {cutoff_filter['threshold']}, the latest training cutoff among the compared "
                         "agents. Run without --after-cutoff, or mine newer fixes.")
    if weak_filter and not latest and weak_filter["dropped"]:
        empty_message = (f"No tasks left to score: all {weak_filter['before']} tasks run have weak tests "
                         f"(fewer than {weak_below:g} of the broken variants caught). Run without --drop-weak, "
                         "or lower --weak-below.")

    fix_dates = sorted(_fix_date(t.fix_date) for t in reported if t.fix_date)
    return {
        "headline": _headline(rows) if rows or empty_message == "No runs yet." else (
            "No tasks left after dropping weak tests" if weak_filter and weak_filter["dropped"] and not (
                cutoff_filter and cutoff_filter["threshold"] and not cutoff_filter["remaining"])
            else "No tasks after the training cutoff"),
        "harness": _harness_check(rows),
        "fix_span": f"{fix_dates[0]} to {fix_dates[-1]}" if fix_dates else UNKNOWN,
        "fix_dates": (fix_dates[0], fix_dates[-1]) if fix_dates else None,
        "repo": meta.repo if meta else UNKNOWN,
        "source": meta.source if meta else UNKNOWN,
        "branch": meta.branch if meta else UNKNOWN,
        "commit_range": f"{_short(meta.newest_commit)}..{_short(meta.oldest_commit)}" if meta else UNKNOWN,
        "commits_scanned": meta.commits_scanned if meta else UNKNOWN,
        "candidates": len(all_tasks),
        "valid": len(valid),
        "rejected": len(rejected),
        "pending": pending,
        "reasons": sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0])),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "run_ids": run_ids,
        "agents": agent_order,
        "scoreboard": rows,
        "cost_note": _cost_note(rows, mixed_cost),
        "tasks": task_rows,
        "cutoff_rows": cutoff_rows,
        "cutoff_warnings": [_cutoff_warning(c) for c in cutoff_rows if c.warn],
        "sources": [(s, SOURCE_LABELS[s]) for s in sources],
        "source_rows": source_rows,
        "sources_lede": SOURCES_LEDE,
        "cutoff_filter_text": _cutoff_filter_text(cutoff_filter),
        "weak_filter_text": _drop_weak_text(weak_filter, weak_below),
        "strength_counts": strength_counts,  # None: no task has a score, so no strength section or column
        "strength_rows": strength_rows,
        "weak_below": weak_below,
        "filters": {"after_cutoff": after_cutoff, "drop_weak": drop_weak, "weak_below": weak_below,
                    "cutoff_threshold": cutoff_filter["threshold"] if cutoff_filter else None},
        "empty_message": empty_message,
        "caveats": _with_sandbox_caveat(_with_statement_caveat(CAVEATS, reported),
                                        {r.sandbox for _, r in latest.values() if not _is_builtin(r.agent)},
                                        gvisor=any("gvisor" in v for v in agent_runtimes.values())),
        "local_warning": _local_warning(history),
        "agent_runtimes": agent_runtimes,
        "runtime_line": _runtime_line(agent_runtimes),
    }


def _cutoff_filter_text(f: dict | None) -> str:
    if f is None:
        return ""
    if f["threshold"] is None:
        return ("Filter --after-cutoff is on, but no compared agent has a cutoff in hindfix.toml, "
                f"so nothing was filtered: {f['tasks_before']} tasks scored.")
    text = (f"Filter --after-cutoff is on: only fixes dated after {f['threshold']} "
            f"(the cutoff of {', '.join(f['agents'])}, the latest among the compared agents). "
            f"{f['remaining']} of {f['tasks_before']} tasks remain")
    if f["undated"]:
        text += f"; {f['undated']} without a fix date excluded"
    return text + "."


# ---------------------------------------------------------------- markdown


def _md(text: object) -> str:
    """Make untrusted text safe inside a GFM table cell."""
    s = str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace("|", "\\|").replace("\n", " ")


def _tilde(text: str) -> str:
    """Escape ~ (GitHub renders ~text~ as strikethrough)."""
    return text.replace("~", "\\~")


def _md_table(header: list[str], rows: list[list[str]], right: set[int] = frozenset()) -> list[str]:
    align = ["---:" if i in right else "---" for i in range(len(header))]
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join(align) + " |"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


def _md_strength_section(ctx: dict) -> list[str]:
    n = ctx["strength_counts"]
    if n is None:
        return []
    L = ["## Test strength", "",
         "How well each task's tests reject broken versions of the real fix (`hindfix strength`). "
         f"Strong: caught/total of at least {ctx['weak_below']:g}; weak: below it; unmeasured: no score. "
         "A missed variant can be an equivalent mutant (same behaviour), so weak is a prompt to look, "
         "not proof. A pass on a weak task is marked unverified; oracle and noop are controls and never marked.", "",
         f"Tasks: {n[STRONG]} strong, {n[WEAK]} weak, {n[UNMEASURED]} unmeasured.", ""]
    L += _md_table(
        ["Agent", "Resolved, all tasks", "Resolved, strong tasks only", "Unverified passes (weak tasks)"],
        [[_md(r.agent), r.all_tasks, r.strong_only, r.unverified] for r in ctx["strength_rows"]],
        right={1, 2, 3},
    )
    return L + [""]


def render_markdown(ctx: dict) -> str:
    L: list[str] = [f"# hindfix report: {_md(ctx['repo'])}", "", f"**{_md(ctx['headline'])}**", ""]
    if ctx.get("local_warning"):
        L += [f"> **Warning: not sandboxed.** {_md(ctx['local_warning'])}", ""]
    if ctx["harness"]:
        h = ctx["harness"]
        parts = ", ".join(f"{n} {f}" + ("" if ok else f" ({e})") for n, f, ok, e in h["checks"])
        L += [("Harness check passed: " if h["ok"] else "**Harness check FAILED, scores can't be trusted:** ") + parts, ""]
    if ctx["cutoff_filter_text"]:
        L += [f"**{_md(ctx['cutoff_filter_text'])}**", ""]
    if ctx["weak_filter_text"]:
        L += [f"**{_md(ctx['weak_filter_text'])}**", ""]
    for w in ctx["cutoff_warnings"]:
        L += [f"**Warning:** {_md(w)}", ""]
    L += [
        f"- **Fixes dated:** {ctx['fix_span']}",
        f"- **Source:** {_md(ctx['source'])}",
        f"- **Branch:** {_md(ctx['branch'])}",
        f"- **Commit range:** `{ctx['commit_range']}`",
        f"- **Commits scanned:** {ctx['commits_scanned']}",
    ]
    tasks_line = f"- **Tasks:** {ctx['candidates']} candidates, {ctx['valid']} valid, {ctx['rejected']} rejected"
    if ctx["pending"]:
        tasks_line += f", {ctx['pending']} not yet validated"
    L.append(tasks_line)
    for reason, n in ctx["reasons"]:
        L.append(f"  - {_md(reason)}: {n}")
    L.append(f"- **Runs included:** {', '.join(ctx['run_ids']) if ctx['run_ids'] else 'none'}")
    if ctx["runtime_line"]:
        L.append(f"- **Container runtime:** {_md(ctx['runtime_line'])}")
    L.append(f"- **Generated:** {ctx['generated_at']}")
    L.append("")

    L += ["## Scoreboard", ""]
    if not ctx["scoreboard"]:
        L += [_md(ctx["empty_message"]), ""]
    else:
        L += _md_table(
            ["Agent", "Resolved", "Pass rate (all attempts)", "Per run", "Tests fixed", "Median duration (s)",
             "Timeouts", "Errors", "Cost (USD)", "Tokens"],
            [
                [_md(r.agent), r.resolved_str, r.pass_rate, r.per_run, r.tests_fixed, r.median_duration, str(r.timeouts), str(r.errors), _tilde(r.cost), r.tokens]
                for r in ctx["scoreboard"]
            ],
            right={1, 2, 3, 4, 5, 6, 7, 8, 9},
        )
        L.append("")
        if ctx["cost_note"]:
            L += [f"<sub>{_tilde(_md(ctx['cost_note']))}</sub>", ""]

        if ctx["cutoff_rows"]:
            L += ["## Training cutoff", "",
                  "Agents with a `cutoff` in hindfix.toml, scored separately on fixes dated on or before "
                  "the model's training cutoff (it may have seen them) and on fixes after it. "
                  "Tasks without a fix date count on neither side.", ""]
            L += _md_table(
                ["Agent", "Cutoff", "Resolved, fixed on or before", "Resolved, fixed after", "No fix date", "Note"],
                [
                    [_md(c.agent), c.cutoff, c.before, c.after, str(c.unknown),
                     "**most tasks predate the cutoff**" if c.warn else ""]
                    for c in ctx["cutoff_rows"]
                ],
                right={2, 3, 4},
            )
            L.append("")

        L += _md_strength_section(ctx)
        if ctx["source_rows"]:
            L += ["## Task descriptions", "", SOURCES_LEDE, ""]
            L += _md_table(
                ["Agent", *[f"Resolved, {label}" for _, label in ctx["sources"]]],
                [[_md(s.agent), *s.scores] for s in ctx["source_rows"]],
                right=set(range(1, len(ctx["sources"]) + 1)),
            )
            L.append("")

        L += ["## Tasks", ""]

        def cell(c: Cell) -> str:
            if c.status == "none":
                return NOT_RUN
            s = f"**{c.label}**" + (" (unverified)" if c.unverified else "") + f" <sub>{_md(c.detail)}</sub>"
            if c.links:
                s += " " + " ".join(f"[{lk.label}]({lk.href})" for lk in c.links)
            return s

        with_strength = ctx["strength_counts"] is not None
        L += _md_table(
            ["Task", "Fix date", *(["Test strength"] if with_strength else []), *[_md(a) for a in ctx["agents"]]],
            [
                [f"`{t.task_id}`<br><sub>{_md(t.statement)}</sub>", t.fix_date,
                 *([t.strength] if with_strength else []), *[cell(c) for c in t.cells]]
                for t in ctx["tasks"]
            ],
        )
        L.append("")

    L += ["## Caveats", ""]
    for i, (title, body) in enumerate(ctx["caveats"], 1):
        L.append(f"{i}. **{title}.** {body}")
    L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- html


def _inline_code(text: str) -> Markup:
    """Escape, then turn `backticked` spans into <code>."""
    parts = str(escape(text)).split("`")
    return Markup("".join(f"<code>{p}</code>" if i % 2 else p for i, p in enumerate(parts)))


def _env() -> jinja2.Environment:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(Path(__file__).parent / "templates"),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=jinja2.StrictUndefined,
    )
    env.filters["inline_code"] = _inline_code
    return env


def render_html(ctx: dict) -> str:
    return _env().get_template("report.html.j2").render(**ctx)


# ---------------------------------------------------------------- machine-readable summary


def control_problems(ctx: dict) -> list[str]:
    """One line per failed control check (oracle below 100%, noop above 0%); controls not run are no problem."""
    harness = ctx["harness"]
    if not harness:
        return []
    return [f"{name} resolved {score}, {expected}" for name, score, ok, expected in harness["checks"] if not ok]


def summary_dict(ctx: dict) -> dict:
    """The report's numbers for CI: per agent resolved/total/pct/cost/median, the control verdict, active filters."""
    problems = control_problems(ctx)
    return {
        "run_ids": ctx["run_ids"],
        "agents": {
            r.agent: {"resolved": r.resolved, "total": r.total, "pct": r.pct,
                      "cost_usd": r.cost_usd, "cost_known": r.cost_known,
                      "cost_estimated": r.cost_estimated > 0, "cost_estimated_count": r.cost_estimated,
                      "cost_estimated_usd": r.cost_estimated_usd,
                      "tokens": r.tokens_total, "tokens_in": r.tokens_in, "tokens_cached": r.tokens_cached,
                      "tokens_out": r.tokens_out, "median_s": r.median_s,
                      "runtimes": ctx["agent_runtimes"].get(r.agent, [])}
            for r in ctx["scoreboard"]
        },
        "controls_ok": not problems,
        "control_problems": problems,
        "tasks": len(ctx["tasks"]),
        "filters": ctx["filters"],
    }


# ---------------------------------------------------------------- entry point


def generate(out_dir: Path | None = None, after_cutoff: bool = False, config: Config | None = None,
             drop_weak: bool = False, weak_below: float = DEFAULT_WEAK_BELOW) -> tuple[list[Path], dict]:
    """Write report.md and report.html; return their paths and the context they were rendered from.
    config: agent cutoffs come from here; default: ./hindfix.toml."""
    out_dir = Path(out_dir) if out_dir is not None else state_dir()
    config = config or load_config()
    cutoffs = {name: a.cutoff for name, a in config.agents.items() if a.cutoff}
    prices = {name: a.price for name, a in config.agents.items() if a.price}
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = build_context(out_dir, cutoffs=cutoffs, after_cutoff=after_cutoff,
                        drop_weak=drop_weak, weak_below=weak_below, prices=prices)
    md = out_dir / "report.md"
    html = out_dir / "report.html"
    md.write_text(render_markdown(ctx))
    html.write_text(render_html(ctx))
    return [md, html], ctx


def write_report(out_dir: Path | None = None, after_cutoff: bool = False, config: Config | None = None,
                 drop_weak: bool = False, weak_below: float = DEFAULT_WEAK_BELOW) -> list[Path]:
    return generate(out_dir, after_cutoff, config, drop_weak, weak_below)[0]


def write_summary(path: Path, ctx: dict) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary_dict(ctx), indent=2) + "\n")
    return path
