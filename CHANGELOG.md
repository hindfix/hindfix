# Changelog

## Unreleased

### Added

- `[sandbox] docker_context`: the Docker context hindfix runs on, e.g.
  `"colima-hindfix"` for a Colima VM only hindfix uses. `DOCKER_HOST` or
  `DOCKER_CONTEXT` in the environment still win. A missing context is an
  error that names the `colima start -p` command.
- `[sandbox] runtime = "gvisor"`: agent, install and test containers run under
  gVisor (`runsc`). hindfix checks the daemon has it before starting. Commands
  run as gVisor's root there (Colima's file sharing needs it); the network
  proxy stays on Docker's default runtime.
- User-namespace remapping: `USERNS=1 scripts/colima-hindfix.sh` turns on
  `userns-remap` in the hindfix VM (and turns off Colima's containerd image
  store, which can't be used with it). hindfix detects it; gVisor containers
  opt out with `--userns=host`.
- Each result records its container runtime (`runtime`: `"default"` or
  `"gvisor"`; older results read as `"default"`). The report header shows a
  "Container runtime" line, the caveats note gVisor, and `report --json` lists
  each agent's `runtimes`.
- `scripts/colima-hindfix.sh`: creates that VM, and with `GVISOR=1` installs a
  checksum-verified gVisor release in it.

### Fixed

- A test left `DOCKER_CONTEXT` set for the rest of the run, which broke image
  builds in the weekly Docker CI job.
- The report's Docker sandbox caveat still said the network stays open; it now
  describes the per-phase allowlist (default) and `network = "bridge"`.
- Every task was flagged `reaped:1` on the docker backend: the container's own
  keepalive process was counted as a leftover. It no longer is.

## 0.1.1 (2026-12-12)

### Added

- Estimated costs: agents that report tokens but no cost (Codex CLI, Gemini
  CLI) get a cost estimated from a new optional agent `price` (USD per million
  tokens: `input`, `cached_input`, `output`), shown as "~$0.31 est." with a
  footnote in report.md and report.html, and flagged with `cost_estimated` in
  the `--json` summary. Results now record a token breakdown (`tokens_in`,
  `tokens_cached`, `tokens_out`); older results get it back from the agent's
  output in the run log. Prices apply at report time, so adding one re-prices
  earlier runs. Costs an agent reports itself (Claude Code) are unchanged.
- Subscription logins: a new optional agent `home_files` copies files from this
  machine into the agent's temp HOME at the start of each task (docker and
  local), e.g. a Codex CLI ChatGPT login. Never baked into an image, written
  into the workspace or logged; discarded with the HOME. A missing file stops
  the run before it starts.
- The commented `[agents.codex]` example now logs in with ChatGPT through
  `home_files`, pins `@openai/codex@0.177.1` and sets a `price`; the Gemini
  example says that Gemini CLI needs an API key.

## 0.1.0 (2026-12-11)

The first release. hindfix turns a repository's own bug-fix history into a
benchmark for coding agents: it rewinds the repo to just before each fix, gives
an agent the bug, and grades the agent's patch with the test the real fix added.

### Commands

- `hindfix init` writes an example `hindfix.toml` (Python, or JavaScript when
  there's a `package.json`).
- `mine` finds candidate bug fixes in the git history: commits that change tests
  and a few source files, and whose message mentions a fix.
- `validate` keeps only fixes whose new test fails before the fix and passes
  after it, run twice each way to drop flaky tests.
- `describe` (optional) replaces the commit message the agent would see with a
  symptom-only bug report, rewritten by an AI from the linked GitHub issue or
  the commit.
- `strength` (optional) breaks each real fix on purpose (partial fixes and small
  mutations) and scores how many broken versions its tests catch.
- `run` gives each agent each bug in a fresh sandbox, with no git history and
  without the fix's tests, then grades its patch.
- `report` writes `report.md`, `report.html` and, with `--json`, a summary for
  CI.
- `all` runs the steps in order.

### Trusting the score

- Built-in controls: `oracle` applies the real fix and must score 100%; `noop`
  changes nothing and must score 0%. `report` and `all` exit with code 3 when
  either check fails.
- Test strength: passes on tasks with weak tests are marked unverified, with
  `--weak-below` and `--drop-weak` in the report.
- Training cutoff: give an agent a `cutoff` date to split its score into fixes
  before and after it (`report --after-cutoff`).
- Task descriptions: the report splits scores by where each description came
  from.

### Sandbox (Docker, the default)

- One container per workspace: no root, no Linux capabilities, read-only
  filesystem, Docker's seccomp and AppArmor profiles, no Docker socket, memory,
  CPU and process limits, and a disk watchdog (`disk_limit`, default 8g).
- A network proxy per workspace with an allowlist per phase: package registries
  while installing, the model API while the agent works, nothing while tests
  run.
- The proxy holds the model API key: the agent only ever sees a placeholder,
  and only the API's own endpoints are allowed.
- Agents other than `oracle` and `noop` don't run on the unsandboxed `local`
  backend unless you opt in with `--unsafe-local`.

### Languages and agents

- Python (pip and pytest) and JavaScript/TypeScript (npm and jest by default;
  set `install` and `test` for others, e.g. pnpm and vitest), both checked end
  to end, on tomlkit and unjs/ufo.
- Agents are shell commands in `hindfix.toml`. The example config runs Claude
  Code headless. Commented examples for OpenAI's Codex CLI and Google's Gemini
  CLI are included but haven't been run yet.

### Known limits

- Docker is required for anything but the controls. On a Mac, Colima works.
- Further sandbox hardening is planned: a dedicated Colima VM (#1), gVisor (#2)
  and user-namespace remapping (#3).
- Costs reported by agents on a subscription login are estimates, not charges.
- The GitHub Action (#13) and the hosted team dashboard (#14) are not released
  yet.
