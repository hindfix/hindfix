<p align="center">
  <img src="https://raw.githubusercontent.com/hindfix/hindfix/main/docs/logo.svg" width="72" height="72" alt="">
</p>

<h1 align="center">hindfix</h1>

<p align="center">
  <b>Your bugs are the benchmark.</b><br>
  Turn a repo's own bug-fix history into a test for coding agents, graded by your own tests.<br>
  <a href="https://hindfix.github.io"><b>hindfix.github.io</b></a>
</p>

<p align="center">
  <img alt="status: alpha" src="https://img.shields.io/badge/status-alpha-D7FF3A?labelColor=111111">
  <img alt="python 3.11+" src="https://img.shields.io/badge/python-3.11%2B-111111">
  <img alt="Python and JavaScript repos" src="https://img.shields.io/badge/repos-Python%20%7C%20JavaScript-111111">
  <a href="https://github.com/hindfix/hindfix/blob/main/LICENSE"><img alt="license Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-111111"></a>
  <a href="https://hindfix.github.io"><img alt="website hindfix.github.io" src="https://img.shields.io/badge/website-hindfix.github.io-D7FF3A?labelColor=111111"></a>
</p>

<p align="center">
  <a href="https://hindfix.github.io">Website</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#results">Results</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#why-you-can-trust-the-score">Why trust it</a> ·
  <a href="#commands">Commands</a> ·
  <a href="#isolation">Isolation</a> ·
  <a href="#roadmap-team-dashboard">Roadmap</a>
</p>

---

Public leaderboards test every model on the same public puzzles, which models
may have memorised and which look nothing like your code. hindfix asks a more
useful question: **which agent fixes *your* bugs, and at what cost?**

It finds past bug fixes in your repository, winds the code back to just before
each one, hands an agent the bug report, and scores the agent's change with the
test your team wrote for that fix. Pass or fail, no rubric, no AI judge.

## Quick start

Needs Python 3.11+, git, and Docker (on a Mac without Docker Desktop:
`brew install colima docker && colima start`).

```sh
pip install hindfix

# the agent runs in Docker, so it needs a key: an Anthropic API key, or a
# token for your own Claude subscription from `claude setup-token`
export ANTHROPIC_API_KEY=...        # or: export CLAUDE_CODE_OAUTH_TOKEN=...

# in the repo you want to benchmark: write the example config (Docker sandbox,
# network allowlist, a `claude` agent), then run everything
cd path/to/your/repo
hindfix init
hindfix all . --agent claude --agent oracle --agent noop
open .hindfix/report.html
```

To work on hindfix itself, see [CONTRIBUTING.md](https://github.com/hindfix/hindfix/blob/main/CONTRIBUTING.md).

`oracle` and `noop` are built-in controls: they must score 100% and 0%, or the
run is flagged as untrustworthy. They need no key, so
`hindfix all . --agent oracle --agent noop` is a free first check that the
repo's tests work with hindfix.

hindfix never stores, uploads or proxies your key. A subscription token is for
your own runs on your own machine or CI; don't put it in a shared service.

## Results

### Python: tomlkit

Claude Code (Sonnet and Haiku) and OpenAI's Codex CLI (GPT-6.1 Terra, with a
ChatGPT login) on [tomlkit](https://github.com/python-poetry/tomlkit), 30 bug
fixes from its history, in Docker behind the network allowlist. Each agent ran
the full set twice; both runs are shown (run 1 · run 2):

| Agent | Bug report it was given | Resolved | Strong tests only | Cost per run | Median time |
| --- | --- | ---: | ---: | ---: | ---: |
| codex (GPT-6.1 Terra) | symptom-only description (`describe`) | **24 · 24 of 30** | 6 · 7 of 10 | ~$0.69 · ~$0.72 est. | 34 · 36 s |
| haiku (Haiku) | symptom-only description (`describe`) | **21 · 24 of 30** | 5 · 7 of 10 | $0.22 · $0.23 | 36 · 30 s |
| claude (Sonnet) | symptom-only description (`describe`) | **21 · 21 of 30** | 6 · 7 of 10 | $1.62 · $1.59 | 19 · 21 s |
| claude (Sonnet) | the fix's commit message | 26 · 27 of 30 | | | |
| oracle | applies the real fix: must be 100% | 30/30 (100%) | 10/10 | | |
| noop | changes nothing: must be 0% | 0/30 (0%) | 0/10 | | |

What the extra checks showed:

- **Commit messages leak the fix.** Given the commit message, Sonnet fixed
  26 and 27 of 30; given only the symptom, 21 both times. With symptom-only
  descriptions rewritten from the linked GitHub issue it fixed 9/16; from the
  commit, 12/14.
- **Many tests are narrow.** `hindfix strength` found only 10 of the 30 tasks
  have tests that reject at least 80% of deliberately broken versions of the
  real fix (19 weak, 1 unmeasured). Most passes land on weak tasks, so the
  report marks them unverified.
- **On strong tests, all three tie.** Codex fixed the most overall (24 both
  runs), but on the 10 tasks with strong tests every agent scored 6 or 5 in
  run 1 and 7 in run 2. The overall gap between agents comes mostly from weak
  tasks. Codex's cost is estimated from tokens at OpenAI's API price for the
  model (`price`); Claude Code reports its own.
- **Run-to-run noise is about three tasks.** Between its two runs each agent
  changed result on 2 or 3 of the 30 tasks (Codex 2, Sonnet 2, Haiku 3), and
  Haiku's total moved from 21 to 24. So a gap of 3 or fewer between two
  single runs is not a real difference: run each agent more than once before
  you compare.
- **The cheapest model held its own.** Haiku matched or beat Sonnet in both
  runs at about a seventh of the cost (API prices). On this repo, the cheaper
  model is worth trying.

The HTML report has the standings, every run's score, a task-by-task grid with
each patch and log, and the caveats.

### JavaScript: unjs/ufo

10 valid tasks from [unjs/ufo](https://github.com/unjs/ufo) (TypeScript, vitest,
pnpm), in Docker behind the network allowlist. oracle 10/10, noop 0/10.

| Agent | Bug report it was given | Resolved | Strong tests only | Cost | Median time |
| --- | --- | ---: | ---: | ---: | ---: |
| haiku (Haiku) | symptom-only description (`describe`) | **10/10** | 5/5 | $0.03 | 15 s |
| codex (GPT-6.1 Terra) | symptom-only description (`describe`) | **10/10** | 5/5 | ~$0.15 est. | 32 s |
| claude (Sonnet) | symptom-only description (`describe`) | **10/10** | 5/5 | $0.25 | 10 s |
| claude (Sonnet) | the fix's commit message | 9/10 | 4/5 | | |

All three agents fixed every bug, so ufo's ten tasks are too easy to tell them
apart; the cheapest did as well as the rest. Unlike tomlkit, hiding the commit
message didn't lower the score (one run each, so 9 vs 10 is within noise).
Test strength: 5 strong tasks, 4 weak, 1 unmeasured (its fix had no lines to
vary), so 4 of the 10 passes are unverified.

## How it works

<p align="center">
  <img src="https://raw.githubusercontent.com/hindfix/hindfix/main/docs/pipeline.svg" width="860" alt="hindfix pipeline: mine, validate, describe, run, report; strength (optional) feeds the report">
</p>

| Stage | What it does |
| --- | --- |
| **mine** | Walks the default branch, newest first. A commit becomes a candidate when it changes tests and at most 5 source files (200 lines), and its message mentions a fix. |
| **validate** | Runs the tests twice on the fix and twice on the commit before it. Keeps the task only if a test fails before and passes after; flaky tests are dropped. |
| **describe** (optional) | Replaces the commit message the agent would see with an AI-written bug report that describes only the symptom, based on the GitHub issue the fix links when there is one. See [Task descriptions](#task-descriptions). |
| **run** | Gives each agent a fresh copy of the code before the fix, with no history to look up the answer, then scores its changes in a clean copy with the real fix's tests. |
| **report** | Writes `report.md` and a self-contained `report.html`. |

Each stage reads and writes JSON under `./.hindfix/` (or `$HINDFIX_STATE_DIR`), so any stage can be rerun
on its own. A task counts as resolved when every test the fix made pass now
passes and no test that passed before breaks.

## Why you can trust the score

| Check | What it guards against |
| --- | --- |
| **Controls on every run**: `oracle` applies the real fix (must be 100%), `noop` changes nothing (must be 0%) | A broken environment, test runner or scorer |
| **Fair questions only**: a test must fail before the fix and pass after, twice; flaky tests are dropped | Tasks with no real, checkable answer |
| **No way to the answer**: one fresh commit with no history; the grading tests are hidden until scoring; test edits are dropped | Looking up or rigging the fix |
| **Symptom-only descriptions** (`describe`) | Commit messages and issues that give the fix away |
| **Training-cutoff split** (`cutoff`, `--after-cutoff`) | Scores inflated by memorised public fixes |
| **Test strength** (`strength`) | Narrow tests that let a wrong fix pass; such passes are marked unverified |
| **Sandbox**: container, network allowlist, memory, CPU and disk limits | An agent reaching your machine or the open internet |

## Commands

```sh
hindfix init [--language python|javascript] [--force]   # write an example hindfix.toml here
hindfix mine <repo-path-or-url> [--since 2025-06-01] [--max-commits 500] [--no-keyword-filter]
hindfix validate [--limit N] [--sandbox local]       # stops once N tasks are valid
hindfix describe [--limit N] [--task ID ...] [--no-issues] [--no-rewrite] [--force]
hindfix strength [--limit N] [--task ID ...] [--max-variants 10] [--sandbox local]   # optional
hindfix run --agent NAME [--agent NAME ...] [--limit 10] [--task ID ...] [--hints] [--sandbox local --unsafe-local]
hindfix report [--after-cutoff] [--weak-below 0.8] [--drop-weak] [--json PATH] [--no-fail-on-controls]
hindfix all <repo-path-or-url> --agent NAME [--limit 10] [--sandbox local --unsafe-local] [--describe] [--json PATH] [--no-fail-on-controls]
```

| Option | Use it to |
| --- | --- |
| `--since DATE` | keep only fixes newer than the model's training data |
| `--after-cutoff` | score only fixes dated after every compared agent's `cutoff` (see [Agents](#agents)) |
| `--weak-below F` | report: a task whose tests reject less than this fraction (0 to 1, default 0.8) of the broken fix variants is weak (see [Test strength](#test-strength-optional)) |
| `--drop-weak` | report: score only tasks with strong or unmeasured tests, and say how many were dropped; combines with `--after-cutoff` |
| `--task ID` | rerun specific tasks |
| `--hints` | also tell the agent the hidden tests' names and the function signatures they call, never the test code; scored as a separate entry, e.g. `claude+hints` (Python repos only) |
| `--sandbox` | choose `docker` (default) or `local` for this command, overriding `hindfix.toml` (see [Isolation](#isolation)) |
| `--unsafe-local` | (`run`, `all`) allow agents other than oracle and noop on the local backend, where they are not sandboxed |
| `--describe` | (`all` only) run `describe` between validate and run |

## Task descriptions

By default an agent gets the fix commit's message as its bug report. Commit
messages often say what to change ("write ESC as `\u001b` instead of `\e`"),
which makes a task easier than a real bug. `hindfix describe` gives each valid
task a description of the symptom instead. It is a separate step because it
uses the network and an AI model; mining and validation stay free and offline.

Every description is written by an AI rewrite, from the linked GitHub issue
when there is one, so the agent never sees text that names the cause:

| Source | Where the text comes from | Honest limits |
| --- | --- | --- |
| `issue+rewrite` | The GitHub issue the commit links: `Fixes #N`, `Closes #N`, `Resolves #N`, or `(#N)` when #N is a pull request whose body links an issue (title and body only, no comments; patch blocks removed; capped at 4000 characters). The `[describe]` command rewrites it, also given the commit message, the fix's diff and the failing test names: it keeps the reproduction, actual vs expected behaviour and versions, and drops any cause, internal file or function names, patches and fix suggestions. | An AI rewrite can be imperfect: it can leave a hint in, or lose a detail of the symptom. |
| `rewrite` | No usable issue: the same command rewrites the commit message as a short user-side report with no cause, file names or fix. | As above, and the symptom is reconstructed rather than reported by a user. |
| `issue` | Only with `describe --no-rewrite`: the raw issue text. | **Can leak the fix.** Reporters often diagnose the bug: on tomlkit, issue #725 gives the exact one-line fix and #731 has a "Cause" section naming the internal functions. |
| `commit` | No issue and no rewrite, or the rewrite failed: the commit message, as before. A failed rewrite never falls back to raw issue text. | Often describes the fix. |

Issues are read through `gh api` when the GitHub CLI is logged in, otherwise
anonymously (60 requests an hour; on a rate limit `describe` stops asking and
falls back). Only repos whose `origin` is on GitHub are looked up. The rewrite
also rates how much the original commit message (`commit_hint`) and the issue
(`issue_hint`) give the fix away: `none`, `some` or `solution`.

The task file keeps the original `statement`, and adds `prompt_statement` (what
the agent sees), `statement_source`, `statement_ref` (the issue, e.g.
`owner/repo#123`), `commit_hint` and `issue_hint`. Tasks that already have a
description are skipped unless `--force`; a failed attempt never erases one.
When the scored tasks use more than one source, the report splits each agent's
score by source.

The rewrite command is set in `hindfix.toml`. It runs on your machine, in an
empty temporary folder, reads the prompt on stdin, and must print a JSON object
`{"report": "...", "commit_hint": "none|some|solution", "issue_hint": "none|some|solution"}`
(`issue_hint` only when an issue was given):

```toml
[describe]
cmd = 'claude -p --model claude-sonnet-5-5 --tools "" --safe-mode --setting-sources local --no-session-persistence --output-format text'
timeout_s = 180
```

The default runs Claude Code headless with your existing login and no tools.

## Test strength (optional)

A task's tests can be too narrow, so that a wrong or half-done fix still
passes them. `hindfix strength` checks this for valid tasks, with no model
cost: it breaks the real fix on purpose and counts how many broken versions
the task's tests reject. The broken versions are the fix with one of its
hunks left out, and small changes to the lines the fix added or changed: a
flipped comparison (`<` / `<=`, `==` / `!=`), `and` / `or` (`&&` / `||`),
`True` / `False`, an integer off by one, or the line deleted. Up to
`--max-variants` (default 10) are tried per task, picked in a fixed order
(`--seed` changes it), each in a fresh install like `validate`.

The score is saved on the task, e.g. `"test_strength": {"caught": 9, "total": 10,
"missed": ["partial fix: hunk 2/3 (src/x.py:41) left out"], ...}`. A broken version that fails to
install or crashes the test run counts as rejected, with the reason recorded.
Tasks that already have a score are skipped unless you pass `--task` or `--redo`.

**In the report.** Once any task in the report has a score, `hindfix report`
adds a "Test strength" section and a strength column (e.g. `9/10`, or `–`
when unmeasured) to the per-task table. Each task is:

- **strong** if caught/total is at least `--weak-below` (default 0.8; exactly at it counts as strong),
- **weak** if below it,
- **unmeasured** if it has no score, no variants, or a recorded error.

The section gives the task counts, each agent's score on all tasks next to its
score on strong tasks only, and its "unverified passes": passes on weak tasks,
which are also marked in the task table. oracle and noop are controls and are
never marked. `--drop-weak` scores only strong and unmeasured tasks and
notes in the header how many it dropped; with `--after-cutoff` the cutoff
filter runs first and both notes appear. Without any scores, the report is
unchanged.

Read a weak label as a prompt to look, not as proof. A "missed" variant can be
an equivalent mutant, a change that leaves the behaviour the same, which no
test could reject. Strength is also measured only on the variants generated
(at most `--max-variants`, picked from a fixed set of edits), so it is
evidence about those wrong fixes, not about every wrong fix.

## CI / automation

### GitHub Action

[hindfix/action](https://github.com/hindfix/action) runs hindfix on your own
GitHub runners, by hand or on a schedule. Code never leaves the runner; the
report lands in the run summary and as an artifact, and progress is kept on a
`hindfix-state` branch so later runs skip validation.

```yaml
# .github/workflows/hindfix.yml
on:
  workflow_dispatch:
  schedule: [{ cron: "0 3 * * 1" }]   # weekly
permissions: { contents: write }      # for the hindfix-state branch
jobs:
  bench:
    runs-on: ubuntu-latest
    timeout-minutes: 300
    steps:
      - uses: actions/checkout@v7
        with: { fetch-depth: 0 }      # mining needs the full history
      - uses: hindfix/action@v1
        with:
          agents: claude oracle noop  # default: oracle noop (free)
          limit: "30"
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

Inputs, outputs, state modes and security notes are in
[its README](https://github.com/hindfix/action#readme).

### Building blocks

For other CI systems, or your own scripts:

- **State directory.** `HINDFIX_STATE_DIR` replaces `./.hindfix` for every stage: tasks, runs, `meta.json`, validation logs, `repo` clone and the report files. A relative value is relative to the current directory. Point it at a checked-out state branch or a cache path.
- **JSON summary.** `hindfix report --json summary.json` (also on `hindfix all`) writes the report's numbers, with any `--after-cutoff` / `--drop-weak` filter applied and recorded under `filters`:

  ```json
  {"run_ids": ["20260102T000000Z"],
   "agents": {"claude": {"resolved": 7, "total": 10, "pct": 70.0, "cost_usd": 4.2, "cost_known": 10,
                         "cost_estimated": false, "cost_estimated_count": 0, "cost_estimated_usd": null,
                         "tokens": 812000, "tokens_in": 790000, "tokens_cached": 650000, "tokens_out": 22000,
                         "median_s": 95.3, "runtimes": ["gvisor"]}},
   "controls_ok": true, "control_problems": [], "tasks": 10,
   "filters": {"after_cutoff": false, "drop_weak": false, "weak_below": 0.8, "cutoff_threshold": null}}
  ```

  `cost_usd` sums the costs that are known (`cost_known` results), reported or [estimated](#agents) from tokens at the agent's `price` (`cost_estimated` is true when any part is, `cost_estimated_usd` is that part), and is `null` when none is; token totals are `null` when no result has them; `median_s` is `null` for an agent with no results. `runtimes` lists the container runtimes (`"default"`, `"gvisor"`) the agent's reported docker results ran on; empty for oracle and noop and for local results. The report header shows the same as "Container runtime".
- **Exit codes** of `report` and `all`: `0` success; `2` bad usage or config (unknown option, malformed `hindfix.toml`); `3` a control check failed: oracle resolved fewer than all its tasks, or noop resolved any. Controls that were not run are not a failure. Each problem is printed on stderr as `control check failed: ...`, and the report and JSON are still written. `--no-fail-on-controls` keeps exit `0`.

## Configuration

`hindfix.toml` in the current directory; the shipped one is commented throughout.

```toml
[repo]
language = "python"   # or "javascript"
python = "3.12"
install = "pip install -e . && pip install pytest"
test = "python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}"

[sandbox]
backend = "docker"    # the default; "local" runs everything on this machine, unsandboxed
# allow_unsafe_local = true   # needed to run agents other than oracle/noop on local
```

Scoring reads JUnit XML, so any test runner that writes it works.

<details>
<summary><b>JavaScript and TypeScript repos</b></summary>

Run them on the docker backend: it uses a `node:<node>-slim` image with corepack
enabled, so pnpm and yarn install the version the repo's `packageManager` field
pins. Vitest writes JUnit built in; for Jest, add `jest-junit` in the install
command. Tested on [unjs/ufo](https://github.com/unjs/ufo): 10 valid tasks,
oracle 10/10, noop 0/10, and Claude Code (Sonnet) resolved 9/10 in Docker behind
the network allowlist (about 10 seconds and $0.03 a task). Its config:

```toml
[repo]
language = "javascript"
node = "22"
install = "pnpm install --frozen-lockfile"
test = "pnpm exec vitest run --reporter=junit --outputFile={junit} {files}"
```

Language rules (which files are tests, which files a patch may not touch,
default commands) live in a `LanguageProfile` in `hindfix/models.py`.
</details>

## Agents

Two built-in agents check the harness itself: **oracle** applies the real fix
and must score 100%, and **noop** changes nothing and must score 0%. The
report's first line says whether both held.

Any command-line agent can compete. Add a table to `hindfix.toml`:

```toml
[agents.my-agent]
cmd = 'my-agent --task "$(cat "$HINDFIX_PROMPT_FILE")" --yes'
env = ["MY_AGENT_API_KEY", "MY_AGENT_MODE=batch"]   # passed through, or set
setup = []          # commands run first; on docker, baked into the image
docker_setup = []   # docker only: installs into the image, e.g. the agent's CLI
home = "temp"       # local only: "host" keeps your real HOME, for CLIs that keep their login there
timeout_s = 900
# cutoff = "2026-03-01"   # the model's training cutoff, "YYYY-MM-DD"
# allow_hosts = ["api.example.com"]   # docker: the hosts it may reach (default: api.anthropic.com)
# registries = false                  # docker: also the package registries while it works
# inject = ["MY_AGENT_API_KEY"]       # docker: the proxy holds these, the agent gets placeholders
# inject_hosts = ["api.example.com"]  #   where the proxy swaps them in (default: api.anthropic.com)
# inject_endpoints = ["POST /v1/chat/completions"]   # and for which requests only
# home_files = { ".my-agent/login.json" = "~/.config/hindfix/my-agent/login.json" }   # see Subscription logins
# price = { input = 1.00, cached_input = 0.05, output = 5.00 }   # USD per 1M tokens, for estimated costs
```

The agent runs in the workspace and must edit files and exit. It sees only the
variables named in `env`, plus `HINDFIX_WORKSPACE` and `HINDFIX_PROMPT_FILE`. If
it prints JSON with `total_cost_usd`, `num_turns` and `usage`, hindfix records
cost, turns and tokens.

**Estimated costs.** Some agents report tokens but no cost (Codex CLI, Gemini
CLI). hindfix records the breakdown where the agent gives one: all input
(cached reads included), the cached part of it, and all output (reasoning
included). Give the agent a `price` in USD per million tokens (`cached_input`
defaults to `input`) and the report estimates its cost as uncached input ×
`input` + cached input × `cached_input` + output × `output`, shown as
`~$0.31 est.` with a footnote. It is computed when the report is written, so
adding or changing a `price` re-prices earlier runs; results recorded before
hindfix kept the breakdown get it back from the agent's output in the run log
(when it adds up to the recorded token total). An agent's own reported cost
(Claude Code) always wins; when an agent has both, the total adds them and the
footnote says so. The JSON summary carries `cost_usd` (reported plus
estimated), `cost_estimated` (true when any of it is estimated),
`cost_estimated_usd` and the token totals `tokens`, `tokens_in`,
`tokens_cached`, `tokens_out`. Estimates use list prices; under a subscription
they are notional.

With a `cutoff`, the report scores the agent separately on fixes dated on or
before it (the model may have memorised them) and after it, and warns when most
of its tasks predate it. `hindfix report --after-cutoff` scores only fixes newer
than every compared agent's cutoff. Use a cutoff the model's maker has
published; the shipped claude agent sets none.

The shipped **claude** agent runs Claude Code headless with your CLAUDE.md,
plugins, hooks, MCP servers and user settings turned off, and a $1 budget cap
per task. In Docker (the default) it needs a token: run `claude setup-token`
and export `CLAUDE_CODE_OAUTH_TOKEN`. The token stays with hindfix's proxy: the
agent only gets a placeholder (see [credential injection](#credential-injection)).
On the local backend it uses your existing login, but only with the unsafe-local
opt-in (see [Isolation](#isolation)).

### Other agents (Codex CLI, Gemini CLI)

`hindfix.toml` ships commented-out `[agents.codex]` and `[agents.gemini]`
examples (Docker backend; each installs its CLI from npm into the agent image
and may reach only its own hosts). Uncomment one:

| Agent | Login | Hosts allowed |
|---|---|---|
| `codex` (`@openai/codex@0.177.1`, `codex exec`) | ChatGPT subscription, through `home_files` (below); or `OPENAI_API_KEY` | `chatgpt.com`, `ab.chatgpt.com`, `auth.openai.com` (API key: `api.openai.com`) |
| `gemini` (`@google/gemini-cli`, `gemini -p`) | `GEMINI_API_KEY` | `generativelanguage.googleapis.com` |

hindfix does not cap their spend (claude's `--max-budget-usd` has no
equivalent here), so start with a few tasks. Codex reports tokens and turns
and Gemini tokens only, no cost: the codex example sets a `price`, so the
report shows an estimate. Gemini CLI needs an API key (billed to it): Google
ended consumer-subscription access in Gemini CLI on 2026-06-18. The codex
example has been run end to end with a ChatGPT login; the gemini one was
written from the CLI's docs and has not. Check the flags against your
installed version.

### Subscription logins

Some agent CLIs log in with a subscription and keep the login in a file under
HOME (Codex CLI's "Sign in with ChatGPT" writes `~/.codex/auth.json`). The
agent's HOME is a throwaway folder, so hand it the file with `home_files`: a
table from a path under the agent's HOME to a file on this machine.

```toml
home_files = { ".codex/auth.json" = "~/.config/hindfix/codex/auth.json", ".codex/config.toml" = "~/.config/hindfix/codex/config.toml" }
```

At the start of each task, after the install step and before the agent's
command, hindfix copies each file's bytes into that task's temp HOME (folders
0700, files 0600, owned by the uid the agent runs as), on both backends. They
are never baked into the agent image (`setup` and `docker_setup` are, so never
put secrets there), never written into the workspace (so they can't end up in
the patch), never logged, and deleted with the HOME: nothing is written back,
so a token refresh inside a container can't change your copy. A missing or
unreadable file (or one over 1 MiB) stops `run` before it starts. Paths must
stay inside HOME, and `home_files` needs `home = "temp"`.

The trade-off: unlike an [injected](#credential-injection) API key, the agent
can read its login file inside its container. The network allowlist limits
where it could send it (only the agent's `allow_hosts`), but use a separate
login for hindfix, not your everyday one. For Codex:

```sh
mkdir -p ~/.config/hindfix/codex
cat > ~/.config/hindfix/codex/config.toml <<'TOML'
cli_auth_credentials_store = "file"
forced_login_method = "chatgpt"
check_for_update_on_startup = false
[analytics]
enabled = false
TOML
CODEX_HOME=~/.config/hindfix/codex npx -y @openai/codex@0.177.1 login --device-auth
```

then uncomment `[agents.codex]` in `hindfix.toml` (it sets the `home_files`
above, `inject = []` and the ChatGPT hosts) and run `hindfix run --agent codex`.
With an API key instead: `env = ["OPENAI_API_KEY"]`, prefix `cmd` with
`CODEX_API_KEY="$OPENAI_API_KEY"`, drop `home_files` and allow
`api.openai.com`.

## Isolation

|  | `docker` (default) | `local` |
| --- | --- | --- |
| Where the agent runs | its own container, as your uid, no capabilities, read-only system files | a temp folder, as you |
| What it can see | only its workspace, the prompt, its environment and a throwaway home folder | your whole machine, including hindfix's task files and the real fix |
| Network | per phase: package registries while installing, the model API while the agent works, nothing during tests | open |
| Limits | memory, CPUs, processes and disk | none |
| On timeout | every process stopped; if that fails, the container is paused | the process group is stopped |
| Use it for | any agent | oracle and noop; other agents only with the opt-in, and only ones you trust to try honestly |

If Docker isn't running, commands that need it stop with one line saying so:
start it (on a Mac with Colima, `colima start`) or choose the local backend.

### Hardening the Docker VM

Two optional steps, both in `[sandbox]`:

- **A VM only hindfix uses.** `scripts/colima-hindfix.sh` creates a Colima
  profile named `hindfix` (4 CPUs, 4 GiB, a 20 GiB disk that grows as it
  fills) that sees only `~/.cache/hindfix` from your Mac. Set
  `docker_context = "colima-hindfix"` and hindfix uses it; your other Docker
  work stays on your usual VM, and a container escape lands in a VM with
  nothing else in it. `DOCKER_HOST` or `DOCKER_CONTEXT` in the environment
  still take precedence. Colima VMs each reserve their memory, so on an 8 GB
  Mac stop the other one first (`colima stop`).
- **gVisor.** `GVISOR=1 scripts/colima-hindfix.sh` installs gVisor (`runsc`,
  checksum-verified) in that VM; `runtime = "gvisor"` then runs every agent,
  install and test container on gVisor's user-space kernel, so a Linux kernel
  exploit has to break gVisor first. hindfix refuses to start if the VM's
  Docker doesn't have `runsc`. Differences: commands run as root inside
  gVisor (its root, not the VM's, still with no capabilities), because
  Colima's file sharing shows every file as owned by whoever looks and
  gVisor looks as root; files still land on your Mac as yours. The network
  proxy, hindfix's own code, stays on Docker's runtime. Measured on this setup
  (oracle and noop, controls exact on both runtimes): unjs/ufo's 10 tasks took
  1.38x as long under gVisor (28 min against 20 min, mostly pnpm installs),
  10 tomlkit tasks 1.08x (7 min 48 s against 7 min 12 s), and hindfix's Docker
  test suite 1.5x (5 min 12 s against 3 min 28 s). A real agent run is just as good: Claude
  Code (Haiku) fixed all 10 ufo bugs under gVisor, as on the default runtime,
  for $0.033, about 1.24x as long per task. Recommended whenever you run agents
  you don't fully trust; it stays opt-in because it has to be installed in the
  VM.
- **User-namespace remapping.** `USERNS=1 scripts/colima-hindfix.sh` turns on
  Docker's `userns-remap` in that VM, so root inside a container on Docker's
  default runtime is an unprivileged uid range in the VM (uid 100000 and up),
  not the VM's root. It turns off Colima's containerd image store there (Docker
  can't remap with it), so images are rebuilt once. Nothing to set in
  `hindfix.toml`: hindfix notices it. gVisor containers opt out
  (`--userns=host`): gVisor already keeps the VM's kernel out of reach, and
  under remapping its file proxy loses write access to long-lived mounts such
  as the shared pip cache. With both on (`GVISOR=1 USERNS=1`), agents run on
  gVisor and hindfix's network proxy on remapped runc.

**The local backend is not a sandbox.** An agent there runs as you: it can read
and change anything you can, use the network, and read `.hindfix/tasks`, which
hold the real fixes. So `run` and `all` refuse agents other than the built-in
oracle and noop on local, whether it comes from `hindfix.toml` or
`--sandbox local`, unless you opt in with `[sandbox] allow_unsafe_local = true`
or `--unsafe-local`. With the opt-in, each run prints a warning, and the report
header warns that those results were not sandboxed and could have read the
answers. The opt-in does not add any isolation: use it only for agents you
trust, and don't publish their scores as verified. `validate` and `strength`
also run on local (the repo is your choice), with a warning that the repo's
install and test code runs on this machine.

On both backends a patch can't change how tests run: test files and test
harness files (`conftest.py`, `pytest.ini`, `sitecustomize.py`, …) are dropped
from it, the real fix's tests are restored after install, and scoring stops if
installing the patch created or changed any of them. Changes to packaging
config are kept but flagged in the report.

<details>
<summary><b>Docker backend details and known limits</b></summary>

- Hindfix's own files (the captured patch, its git metadata) stay in folders the
  container never sees. Host code never reads or writes through a link in the
  workspace, and never runs the workspace's git configuration.
- Agent install steps are baked into a cached image once per setup list.
  Workspaces live under `~/.cache/hindfix/ws`: give Colima or Docker Desktop
  that folder (it needs nothing else from your home folder).
- **Network allowlist per phase (default).** The container sits on an internal
  network with no route out and no DNS. Its only way out is a proxy that
  allows HTTPS to the hosts of the phase that is running, and nothing before
  the first phase:

  | Phase | May reach (defaults) | Set with |
  | --- | --- | --- |
  | install (venv and install command) | `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org`, `registry.yarnpkg.com`, `repo.yarnpkg.com` | `[sandbox] install_hosts` |
  | agent | `api.anthropic.com`; nothing for the built-in oracle and noop | `[agents.<name>] allow_hosts`, else `[sandbox] agent_hosts` |
  | tests (validate, strength, scoring) | nothing: the container is taken off the network, only loopback is left | fixed |

  An agent gets no package registries unless it opts in with
  `[agents.<name>] registries = true` (then it also gets `install_hosts`):
  `registry.npmjs.org` and PyPI accept uploads too. Add your agent's API host
  there, e.g. `allow_hosts = ["api.openai.com"]`. An entry `"pypi.org"` allows
  that name only, `".example.com"` the domain and every subdomain. Plain HTTP,
  other ports and raw IPs are always refused, and each workspace lists what was
  blocked, by phase. `network = "bridge"` opens everything for every phase and
  `network = "none"` cuts everything.
- **How the switch works.** The proxy stays up for the whole workspace.
  Between two commands (when nothing runs in the container: every command's
  leftover processes are killed when it ends) hindfix tells the proxy the new
  phase through `docker exec` and a Unix socket only processes inside the proxy
  container can reach. The proxy drops every open connection, tunnels included,
  before it confirms, so no connection lasts into the next phase; if it can't
  confirm, the task stops with an error. For the tests phase the container is
  also disconnected from its network.
- **`[sandbox] allow_hosts`** (the old single list) still works: it is used for
  install and agent phases where `install_hosts` or `agent_hosts` is not set,
  so a config that relied on it behaves as before, except that tests now get no
  network. Replace it with the two keys to get the split.
- <a id="credential-injection"></a>**Credential injection (default for the
  Anthropic API).** The agent never gets its real API key or token. When an
  agent's `env` passes `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` through,
  its container gets a random placeholder instead (a fresh one per workspace),
  and hindfix hands the real value to the workspace's proxy for the agent phase
  only. For `api.anthropic.com` the proxy terminates TLS itself and, per
  request:
  - lets through only `POST /v1/messages`, `POST /v1/messages/count_tokens`
    and the two read-only lookups Claude Code makes at start,
    `GET /api/claude_code/policy_limits` and `GET /api/claude_code/settings`
    (your organisation's limits and managed settings, which it then applies);
    any query string passes,
  - requires every `Authorization: Bearer …` / `x-api-key` header to carry the
    placeholder, and swaps the real value in,
  - refuses any other endpoint, a missing or different key, a `Host` header for
    another name, and ambiguous bodies, with a 403 that is listed with the
    workspace's blocked requests,
  - forwards the rest to the real `api.anthropic.com` over verified TLS, without
    cookies, one request per connection.

  The proxy's certificates come from a CA made for that workspace alone, inside
  the proxy container with openssl, and name-constrained to the intercepted
  host(s). Its private key lives in RAM in the proxy container and dies with
  it; the agent's container only gets the certificate, read-only: merged into
  the system bundle and named by `NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE` and
  `REQUESTS_CA_BUNDLE`. Other hosts (the registries) stay plain tunnels the
  proxy can't read. The real value never enters the container's environment or
  files, and never appears in a command line or log.

  For another API, list the names and say where they go:
  `inject = ["OPENAI_API_KEY"]`, `inject_hosts = ["api.openai.com"]` and
  `inject_endpoints = ["POST /v1/responses"]` (required for hosts other than
  `api.anthropic.com`; each entry is `"METHOD /exact/path"`). `inject = []`
  turns it off and passes the real value, as before. Injection needs the docker
  backend with `network = "allowlist"`; with `bridge`, `none` or the local
  backend the agent gets the real value. A CLI that pins certificates or ignores
  all of the trust settings above can't work with it: set `inject = []` for it.
  Misspelt `[agents.<name>]` keys are an error, so a typo can't silently hand
  an agent its key.
- **What the allowlist doesn't stop.** An agent can still send your code to a
  host it is allowed, such as its model API: with injection, only as requests
  to the model under your key (a key of its own is refused). Without injection
  (other APIs, `inject = []`) it can read the key it is given and use one of its
  own: use a separate, spend-capped key. Install commands run code from the repo (and,
  when scoring, from the agent's patch) with the registries open, so a patch
  could upload something while it is installed, though it can't reach the model
  API then. Tests that need the network fail, so such tasks don't validate.
  On Docker's default runtime, containers share the VM's kernel, so a kernel
  exploit could escape the container (into the Colima VM, not macOS);
  `runtime = "gvisor"` puts gVisor's kernel in between.
- **Disk limit.** `[sandbox] disk_limit` (default `"8g"`, e.g. `"4g"` or
  `"512m"`, `"none"` to turn it off) caps what one workspace holds: the repo,
  its venv or `node_modules`, caches, `/tmp` and the home folder. A real pnpm
  install (unjs/ufo) uses about 200 MB. While each install, test or agent
  command runs, hindfix adds up the workspace's size on the host about once a
  second (less often for big trees). Over the limit, every process in the
  container is stopped and the task is recorded as `disk_limit`, as a
  validation reject reason or a run error; an agent that hits it gets no patch
  captured. It is a watchdog, not a quota: a fast writer can overshoot by what
  it writes between two checks. It does not count a file that was deleted
  while still open, nor the shared pip cache that validation workspaces
  write. `/run` and `/var/tmp` are small tmpfs mounts (64 MB and 256 MB) that
  count against `memory`. Docker's `--storage-opt size=` doesn't help here: it
  only covers the container's own (read-only) filesystem and needs xfs, and
  Colima ignores it.
- **Patch code runs inside the test process**, as it must. A patch could in
  principle tamper with test reporting; every patch is kept for inspection.
</details>

## Roadmap: team dashboard

> **Planned, not built yet.** Everything above this section works today.

The next step is a hosted dashboard for teams, designed so the expensive parts
stay with the team that owns the code:

```
your CI (GitHub Actions)                    dashboard
┌─────────────────────────────┐           ┌──────────────────────────┐
│ benchmark runs here,        │  results  │ standings and trends     │
│ on your runners,            │ ────────▶ │ cost per fixed bug       │
│ with your API keys          │  only     │ alerts when a model      │
└─────────────────────────────┘           │ release changes a score  │
                                          └──────────────────────────┘
```

- **Your code never leaves your CI.** Only scores, patches and logs are uploaded.
- **You pay your own model usage** through your own API keys; nothing is resold.
- **Reruns on every model release,** so you see whether a new version is better
  on *your* code before you switch.
- **Free option without the dashboard:** the Action publishes the HTML report
  to your own GitHub Pages.

| Piece | Status |
| --- | --- |
| CLI: mine, validate, run, report | done |
| Docker isolation | done |
| Python repos | done |
| JavaScript and TypeScript repos | done |
| Symptom-only task descriptions (`describe`) | done ([#18](https://github.com/hindfix/hindfix/issues/18)) |
| Score split at each model's training cutoff | done ([#20](https://github.com/hindfix/hindfix/issues/20)) |
| Test strength per task, unverified passes | done ([#21](https://github.com/hindfix/hindfix/issues/21)) |
| CI building blocks: `HINDFIX_STATE_DIR`, `report --json`, exit 3 on broken controls | done ([#13](https://github.com/hindfix/hindfix/issues/13)) |
| GitHub Action runner ([hindfix/action](https://github.com/hindfix/action)) | done ([#13](https://github.com/hindfix/hindfix/issues/13)) |
| Hosted dashboard with history and alerts | planned ([#14](https://github.com/hindfix/hindfix/issues/14)) |

### Security hardening

Already in place: no root and no Linux capabilities in the container, a
read-only filesystem, Docker's seccomp and AppArmor profiles, no Docker socket,
memory, CPU and process limits, a disk limit per workspace
([#4](https://github.com/hindfix/hindfix/issues/4), a watchdog), a network allowlist per phase (registries
only while installing, the model API only while the agent works, nothing while
tests run; [#17](https://github.com/hindfix/hindfix/issues/17)), credential injection (the proxy holds the
model API key and allows only the API's own endpoints; [#5](https://github.com/hindfix/hindfix/issues/5)),
a Colima VM that sees only `~/.cache/hindfix` and that only hindfix uses
(`docker_context`, [#1](https://github.com/hindfix/hindfix/issues/1)), an optional gVisor runtime
(`runtime = "gvisor"`, [#2](https://github.com/hindfix/hindfix/issues/2)), and optional user-namespace
remapping in that VM ([#3](https://github.com/hindfix/hindfix/issues/3)). See
[Hardening the Docker VM](#hardening-the-docker-vm). Further ideas go in issues with the `security` label.

## Caveats

- Commit messages can describe the fix, so a task's statement may give it away;
  `hindfix describe` replaces them with a symptoms-only AI rewrite of the linked issue or the commit.
- Public repositories may be in a model's training data. Fix dates are shown;
  use `--since`, or set each agent's `cutoff` and use `report --after-cutoff`.
- Costs reported on a subscription login are estimates, not charges.

## Development

```sh
.venv/bin/pytest -q    # about 8 minutes; the docker tests skip if Docker isn't running
```

The tests script a small toy repo (a real fix, a docs-only commit, a refactor
and a fake fix). They check that oracle scores 100% and noop 0% on both
backends, and replay a set of cheating agents to check that none of them scores.

## Contributing

See [CONTRIBUTING.md](https://github.com/hindfix/hindfix/blob/main/CONTRIBUTING.md): setup, what a good pull request has,
adding an agent, and the licence of contributions.

## License

hindfix is free and open source under the [Apache License 2.0](https://github.com/hindfix/hindfix/blob/main/LICENSE). Use it,
change it and ship it, commercially or not, on your own code or a client's. The
CLI, the GitHub Action and the self-hosted dashboard are and will stay free.

A hosted team dashboard (history across repos, alerts on new model releases) is
coming soon. For an enterprise setup now, email mail@dotcomaki.com.
