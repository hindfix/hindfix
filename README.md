# hindfix

**Turn any Git repo's own history into a benchmark for coding agents.**

hindfix finds past bug fixes in a repository, winds the code back to just before
each one, asks an agent to make the fix from the commit message, and scores the
result with the tests the real fix added. Your repo, your bugs, your agent: no
public benchmark the model may have memorised.

```sh
hindfix all https://github.com/you/project.git --agent claude --agent oracle --agent noop
open .hindfix/report.html
```

## Example

Claude Code (Sonnet) on [tomlkit](https://github.com/python-poetry/tomlkit),
30 bug fixes from its history, run twice in Docker:

| Agent | Resolved | Tests fixed | |
| --- | ---: | ---: | --- |
| claude | 27/30 (90%) | 112/127 (88%) | the agent under test (best of two runs) |
| oracle | 30/30 (100%) | 127/127 (100%) | applies the real fix: must be 100% |
| noop | 0/30 (0%) | 0/127 (0%) | changes nothing: must be 0% |

The two runs scored 26/30 and 27/30 and disagreed on one task, so the report
shows every run's score, not only the latest. Three bugs beat the agent both
times. About $1.60 a run at API prices, median 15 seconds a task. The HTML
report has the standings, a task-by-task grid with each patch and log, and the
caveats.

## How it works

```
mine  →  validate  →  run  →  report
```

| Stage | What it does |
| --- | --- |
| **mine** | Walks the default branch, newest first. A commit becomes a candidate when it changes tests and at most 5 source files (200 lines), and its message mentions a fix. |
| **validate** | Runs the tests twice on the fix and twice on the commit before it. Keeps the task only if a test fails before and passes after; flaky tests are dropped. |
| **run** | Gives each agent a fresh copy of the code before the fix, with no history to look up the answer, then scores its changes in a clean copy with the real fix's tests. |
| **report** | Writes `report.md` and a self-contained `report.html`. |

Each stage reads and writes JSON under `./.hindfix/`, so any stage can be rerun
on its own. A task counts as resolved when every test the fix made pass now
passes and no test that passed before breaks.

## Install

Needs Python 3.11+, git, and Docker for the isolated backend.

```sh
git clone https://github.com/dotcomaki/hindfix.git && cd hindfix
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

On a Mac without Docker Desktop: `brew install colima docker && colima start`.

## Commands

```sh
hindfix mine <repo-path-or-url> [--since 2025-06-01] [--max-commits 500] [--no-keyword-filter]
hindfix validate [--limit N] [--sandbox docker]      # stops once N tasks are valid
hindfix strength [--limit N] [--task ID ...] [--max-variants 10] [--sandbox docker]   # optional
hindfix run --agent NAME [--agent NAME ...] [--limit 10] [--task ID ...] [--hints] [--sandbox docker]
hindfix report [--after-cutoff]
hindfix all <repo-path-or-url> --agent NAME [--limit 10] [--sandbox docker]
```

| Option | Use it to |
| --- | --- |
| `--since DATE` | keep only fixes newer than the model's training data |
| `--after-cutoff` | score only fixes dated after every compared agent's `cutoff` (see [Agents](#agents)) |
| `--task ID` | rerun specific tasks |
| `--hints` | also tell the agent the hidden tests' names and the function signatures they call, never the test code; scored as a separate entry, e.g. `claude+hints` (Python repos only) |
| `--sandbox` | choose `local` or `docker` for this command, overriding `hindfix.toml` |

### Test strength (optional)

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

## Configuration

`hindfix.toml` in the current directory; the shipped one is commented throughout.

```toml
[repo]
language = "python"   # or "javascript"
python = "3.12"
install = "pip install -e . && pip install pytest"
test = "python -m pytest -q -p no:cacheprovider --junitxml={junit} {files}"

[sandbox]
backend = "docker"    # or "local"
```

Scoring reads JUnit XML, so any test runner that writes it works.

<details>
<summary><b>JavaScript and TypeScript repos</b></summary>

Run them on the docker backend: it uses a `node:<node>-slim` image with corepack
enabled, so pnpm and yarn install the version the repo's `packageManager` field
pins. Vitest writes JUnit built in; for Jest, add `jest-junit` in the install
command. Tested on [unjs/ufo](https://github.com/unjs/ufo): 10 valid tasks,
oracle 10/10, noop 0/10. Its config:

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
```

The agent runs in the workspace and must edit files and exit. It sees only the
variables named in `env`, plus `HINDFIX_WORKSPACE` and `HINDFIX_PROMPT_FILE`. If
it prints JSON with `total_cost_usd`, `num_turns` and `usage`, hindfix records
cost, turns and tokens.

With a `cutoff`, the report scores the agent separately on fixes dated on or
before it (the model may have memorised them) and after it, and warns when most
of its tasks predate it. `hindfix report --after-cutoff` scores only fixes newer
than every compared agent's cutoff. Use a cutoff the model's maker has
published; the shipped claude agent sets none.

The shipped **claude** agent runs Claude Code headless with your CLAUDE.md,
plugins, hooks, MCP servers and user settings turned off, and a $1 budget cap
per task. Locally it uses your existing login. In Docker it needs a token:
run `claude setup-token` and export `CLAUDE_CODE_OAUTH_TOKEN`.

## Isolation

|  | `docker` | `local` (default) |
| --- | --- | --- |
| Where the agent runs | its own container, as your uid, no capabilities, read-only system files | a temp folder, as you |
| What it can see | only its workspace, the prompt, its environment and a throwaway home folder | your whole machine, including hindfix's task files and the real fix |
| Network | per phase: package registries while installing, the model API while the agent works, nothing during tests | open |
| Limits | memory, CPUs, processes and disk | none |
| On timeout | every process stopped; if that fails, the container is paused | the process group is stopped |
| Use it for | any agent | agents you trust to try honestly |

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
- **What the allowlist doesn't stop.** An agent can still send your code to a
  host it is allowed, such as its model API (with a key of its own, too: the
  proxy can't tell keys apart), and it can read the API token it is given: use
  a separate, spend-capped key. Install commands run code from the repo (and,
  when scoring, from the agent's patch) with the registries open, so a patch
  could upload something while it is installed, though it can't reach the model
  API then. Tests that need the network fail, so such tasks don't validate.
  Containers share the VM's kernel, so a kernel exploit could escape the
  container (into the Colima VM, not macOS).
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
| GitHub Action runner | planned ([#13](../../issues/13)) |
| Hosted dashboard with history and alerts | planned ([#14](../../issues/14)) |

### Security hardening

Already in place: no root and no Linux capabilities in the container, a
read-only filesystem, Docker's seccomp and AppArmor profiles, no Docker socket,
memory, CPU and process limits, a disk limit per workspace
([#4](../../issues/4), a watchdog), a network allowlist per phase (registries
only while installing, the model API only while the agent works, nothing while
tests run; [#17](../../issues/17)), and a Colima VM that sees only
`~/.cache/hindfix`. Next, most useful first (tracked as issues with the
`security` label):

| Step | What it closes | Size | Issue |
| --- | --- | --- | --- |
| A dedicated Colima VM for hindfix (`colima start -p hindfix`) | A container escape landing in a VM that holds other projects' containers and images | small | [#1](../../issues/1) |
| gVisor runtime (`runtime = "gvisor"`), on by default for untrusted agents | Linux kernel exploits: each container gets its own user-space kernel | medium | [#2](../../issues/2) |
| User-namespace remapping in Docker | Root inside the container being root in the VM after an escape | small–medium | [#3](../../issues/3) |
| The proxy holds the real API key and allows only the model API's endpoints | Agents reading their API key, or sending code out through the API with another key | large | [#5](../../issues/5) |

## Caveats

- Commit messages can describe the fix, so a task's statement may give it away.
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
