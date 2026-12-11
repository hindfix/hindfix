# Security policy

hindfix runs code it doesn't trust: a repository's install and test scripts,
and coding agents with shell access. Its sandbox is meant to keep that code away
from your machine, your keys and the real fixes. Reports that break any of this
are very welcome.

## Reporting a vulnerability

Please don't open a public issue. Instead, either:

- use **Report a vulnerability** on the repository's
  [Security tab](https://github.com/hindfix/hindfix/security/advisories/new), or
- email **mail@dotcomaki.com**.

Include what you did, what happened, and the hindfix version (`pip show
hindfix`). You'll get a reply within a week. Once a fix is out, we'll credit you
in the advisory unless you'd rather not be named.

## In scope

- Escaping the Docker sandbox, or reaching files, processes or networks it
  should block.
- An agent reading the real fix, the hidden tests or the repository history
  during a run.
- An agent reading the real model API key (it should only see a placeholder),
  or using the model API's allowed host for anything but its own endpoints.
- Network access outside the allowlist for the current phase.
- Ways to make a wrong patch score as a pass, or to break the `oracle`/`noop`
  controls without the report saying so.

## Out of scope

- The `local` backend, which is unsandboxed by design and needs an explicit
  `--unsafe-local` opt-in for agents.
- Problems in Docker, Colima, the Linux kernel or an agent CLI itself; please
  report those upstream. Known hardening gaps are tracked in issues #1–#3.

## Supported versions

Security fixes go into the latest release.
