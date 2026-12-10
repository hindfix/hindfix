# rewind

Turn any Git repo's own history into a benchmark for coding agents.

rewind finds past bug-fix commits, rewinds the repo to just before each fix,
asks an agent to fix the bug from the commit message, and scores it by running
the tests the real fix added or changed.

```
rewind all https://github.com/you/project.git --agent claude --agent oracle --agent noop
open .rewind/report.html
```

## How it works

```
mine  ->  validate  ->  run  ->  report
```

Each stage reads and writes JSON under `./.rewind/` in the current directory,
so any stage can be rerun on its own.

| Stage | What it does |
| --- | --- |
| `mine` | Walks the default branch (newest first, no merges). A commit becomes a candidate task when it touches at least one test file and one source file, changes at most 5 source files and 200 lines, and its message is at least 40 characters and mentions a fix (`fix`, `bug`, `regression`, `closes #`, `resolves #`). |
| `validate` | Runs the task's tests twice on the fix commit and twice on the parent with the new tests. Keeps the task only if some test fails before and passes after (`fail_to_pass`). Flaky tests are dropped. Rejected tasks keep a reason: `install_failed`, `no_failing_test`, `flaky`, `timeout`, `harness_error`. |
| `run` | For each valid task and agent: builds a workspace from `git archive` of the parent commit with a single fresh commit (no history, remotes or tags to find the fix), installs, writes the prompt, runs the agent, captures its diff, and scores it in a fresh workspace with the fix commit's tests. Resolved = every `fail_to_pass` test passes and every previously passing test still passes. |
| `report` | Writes `report.md` and a single-file `report.html`: the standings, a task-by-task grid with links to each patch and log, and the caveats. |

Built-in agents check the harness itself: `oracle` applies the real fix and must
score 100%; `noop` changes nothing and must score 0%. The report says so at the top.

## Install

Python 3.11+ and git.

```
git clone https://github.com/dotcomaki/rewind.git && cd rewind
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

## Commands

```
rewind mine <repo-path-or-url> [--max-commits 500] [--since DATE] [--no-keyword-filter]
rewind validate [--limit N]          # stop once N tasks are valid
rewind run --agent NAME [--agent NAME ...] [--limit 10]
rewind report
rewind all <repo-path-or-url> --agent NAME [--limit 10]
```

Use `--since 2025-06-01` to keep only fixes newer than a model's training data.

## Configuration: `rewind.toml`

Read from the current directory. See the commented [`rewind.toml`](rewind.toml).

```toml
[repo]
language = "python"   # python (javascript profile defined, not yet tested end to end)
python = "3.12"       # interpreter for each workspace venv
install = "pip install -e . && pip install pytest"
test = "python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}"
```

Everything language-specific (which files are tests, environment setup, default
commands, which files a patch may not touch) lives in a `LanguageProfile` in
`rewind/models.py`. Scoring reads JUnit XML, so any test runner that writes it can work.

## Bring your own agent

Any command-line agent works. Add a table to `rewind.toml`:

```toml
[agents.my-agent]
cmd = 'my-agent --task "$(cat "$REWIND_PROMPT_FILE")" --yes'
setup = []                       # commands run first (count against timeout_s)
env = ["MY_AGENT_API_KEY",       # passed through from your shell if set
       "MY_AGENT_MODE=batch"]    # or set to a fixed value
home = "temp"                    # "host" keeps your real HOME (CLIs that store their login there)
timeout_s = 900
```

The agent runs with cwd set to the workspace. It sees only the variables named in
`env` plus `REWIND_WORKSPACE` and `REWIND_PROMPT_FILE`. It must edit files and
exit; it should not commit (if it does, the change is still captured). If it
prints JSON with `total_cost_usd`, `num_turns` and `usage` or `modelUsage`,
rewind records cost, turns and tokens. On timeout it gets SIGINT, then SIGTERM,
then SIGKILL.

The shipped `claude` agent runs Claude Code headless on your existing login
(`home = "host"`), with your CLAUDE.md, plugins, hooks, MCP servers and user
settings turned off, and a $1 budget cap per task. See the comments in
`rewind.toml` for each flag.

## Isolation and scoring integrity

There is no Docker backend yet. The local sandbox gives every workspace its own
temp directory, venv, HOME and TMPDIR, passes only named environment variables,
kills the whole process group on timeout, and kills any leftover process from a
workspace before it is deleted.

A model patch can't change how tests run: test files and test-harness files
(`conftest.py`, `pytest.ini`, `tox.ini`, `sitecustomize.py`, `*.pth`) are dropped
from it, the fix commit's tests are restored after install, and scoring is refused
if the workspace changes before the tests start. Edits to packaging config are
kept but flagged in the report.

What it does not do: confine the filesystem or network. Agents run as you, so
an agent that goes looking can find rewind's working directory (with the task
files and the real fix), and its source changes run inside the test process.
That is fine for agents you trust to try honestly; treat other scores as
unverified until the Docker backend lands.

## Caveats

- Commit messages can describe the fix, so statements may leak it.
- Public repos may be in a model's training data. Fix dates are shown; use `--since`.
- Costs reported on a subscription login are estimates, not charges.

## Tests

```
.venv/bin/pytest -q      # about 5 minutes: real installs on a scripted toy repo
```

`tests/make_toy_repo.py` scripts a small repo with a real fix, a docs-only commit,
a refactor and a fake fix. `tests/test_e2e.py` checks oracle 100% and noop 0%;
`tests/test_integrity.py` replays known cheating agents and checks none scores.
