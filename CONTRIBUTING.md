# Contributing to hindfix

Thanks for wanting to help. Bug reports, new agent configs, language support
and fixes are all welcome.

## Before you start

- **Small fix or docs:** open a pull request directly.
- **Anything bigger** (a new command, a sandbox change, a new language): open an
  issue first, so we can agree on the approach before you spend time on it.
- **Security problems:** don't open a public issue. Email mail@dotcomaki.com
  with the details and we'll reply before anything is published.

## Development setup

```sh
git clone https://github.com/dotcomaki/hindfix.git && cd hindfix
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
source .venv/bin/activate
pytest -q
```

The full suite takes about 25 minutes, because some tests build Docker images
and run real sandboxes. They need a running Docker (on a Mac without Docker
Desktop: `brew install colima docker && colima start`). While you work, run
just the files you touched, for example `pytest -q tests/test_report.py`.

## What a good pull request has

- **Tests** for the change. Integrity code (validation, test strength, the
  sandbox, the network proxy, task descriptions) needs a test that fails
  without the change.
- **No weaker guarantees.** The benchmark is only useful if a score can be
  trusted. A change must not let an agent see the real fix, the hidden tests,
  the repo history or the network beyond what the config allows. If it
  changes what an agent can reach, say so in the description.
- **Docs** updated: the README, and the comments in `hindfix.toml` for any new
  config key. Unknown config keys are errors on purpose, so a typo never
  silently changes behaviour.
- **One topic per pull request,** with a description of what changed and why.

## Adding an agent

Agents are shell commands in `hindfix.toml` (see "Bring your own agent" in the
README). A new agent example should:

- read the task from `$HINDFIX_PROMPT_FILE` and never wait for a human;
- pass only the key it needs through `env`, and list its API host in
  `allow_hosts`;
- turn off telemetry, auto-update and the user's own config files where the
  CLI allows it, so every run starts the same way.

## Licence of contributions

hindfix is source-available under the
[Functional Source License 1.1, ALv2 Future License](LICENSE.md). By opening a
pull request you agree that your contribution is licensed under the same terms
as the project, including its conversion to Apache 2.0 two years after each
release.

## Code of conduct

Be kind and assume good faith. Criticise code, not people. Harassment of any
kind isn't tolerated, and maintainers may remove comments or contributors that
break this.
