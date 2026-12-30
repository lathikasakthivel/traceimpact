## What changed and why

<!-- Describe the behaviour change and the problem it solves. Link related issues. -->

## Type

- [ ] Bug fix
- [ ] Feature
- [ ] Documentation / contributor experience
- [ ] Tests / fixtures
- [ ] Refactor without behaviour change

## How it was verified

<!-- Commands run and actual results. Label anything not run. -->

- [ ] `python -m pyflakes src/traceimpact tests`
- [ ] `python -m pytest -o addopts="" -q -m "not integration"`
- [ ] Integration tests with PostgreSQL (when relevant):
      `TRACEIMPACT_TEST_DATABASE_URL=... python -m pytest -o addopts="" -q -m integration tests/integration`
- [ ] Demo or manual check (describe)

## Compatibility and safety

- [ ] Existing exit codes and config compatibility are preserved (or migration is documented).
- [ ] No non-isolated database is mutated without explicit opt-in.
- [ ] Credentials/DSNs/tokens are masked in output, logs and reports.
- [ ] Tests were added or updated for meaningful behaviour changes.
- [ ] Docs (`README.md`, `docs/*.md`) and `CHANGELOG.md` are updated for user-facing changes.

## Limitations / follow-ups

<!-- Note any unverified environment coverage (Docker, HypoPG, live CI, other OS/Python versions). -->
