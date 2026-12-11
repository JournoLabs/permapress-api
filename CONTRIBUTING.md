# Contributing to the PermaPress API

## Sign off your commits

Contributions are accepted under the [Developer Certificate of Origin](https://developercertificate.org/).
Each commit carries a `Signed-off-by` line with your name and email, which `git commit -s` adds. The
DCO check on pull requests fails a commit without one. There is no CLA.

## Branches

Open pull requests against `staging`. Every change lands there first and deploys to the staging
environment. `main` is the commit production runs and moves only by promotion from `staging`, so
don't target it. Changes from the maintainers arrive as pull requests too and go through the same
CI and review.

## Before you open a pull request

Install the hooks once per clone, which also runs pre-commit:

```bash
git config core.hooksPath .githooks
```

The `commit-msg` hook asks each message to name an issue in the PermaPress repository
(`Refs JournoLabs/permapress#N`) or to say `Refs: none`.

Run `just pytest` for the tests, and `uv run ruff check`, `uv run ruff format --check` and
`uv run mypy` on what you changed. Tests can't reach the network: mock the client, or add the host
to `tests/network_allowlist.json` with a reason. [`AGENTS.md`](./AGENTS.md) describes the apps and
the conventions they follow.

## Decisions

Product and design decisions are recorded in the PermaPress repository, under
`docs/imprint/decisions/`. If a change here contradicts one, propose a new record there rather than
working around it.

## Licence

By contributing you agree that your contribution is licensed under the [MIT licence](./LICENSE).
The name and mark are covered separately, in [`TRADEMARK.md`](./TRADEMARK.md).
