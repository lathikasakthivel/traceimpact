# Contributing to PlanGuard

Thanks for considering a contribution. PlanGuard is an open-source,
local-first PostgreSQL performance engineering platform; contributions of code,
tests, docs, bug reports and design feedback are welcome.

## Ground rules

- Be respectful and constructive; assume good intent.
- Keep changes focused; do not mix refactors with behaviour changes unless
  discussed first.
- Do not use mocks as substitutes for real functionality in product code.
  Tests may use doubles, and integration tests should exercise real
  PostgreSQL.
- Never mutate a non-isolated target database without explicit opt-in.
- Update docs and `CHANGELOG.md` with user-facing changes.

## Getting started

```bash
git clone <your-plan-guard-checkout> planguard
cd planguard
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -e ".[dev,api]"
python -m pytest -o addopts="" -q -m "not integration"
python -m pyflakes src/planguard tests
```

Integration tests need a reachable PostgreSQL with `CREATEDB`:

```bash
export PLANGUARD_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
python -m pytest -o addopts="" -q -m integration tests/integration
```

See [docs/development.md](docs/development.md) for the test map, layout and
conventions.

## Reporting bugs

Open an issue with:

- PlanGuard version (`planguard --version`), Python version, PostgreSQL version
  and OS;
- the command you ran and the `planguard.yml` section involved (redact
  credentials);
- the full error message / exit code, and the relevant report or JSON output
  (redact any sensitive SQL or data);
- whether `isolation.mode` was `scratch`, `docker` or `none`.

If a benchmark result looks wrong, include `planguard doctor` output and the
query's directives, and say whether the query has side effects outside a
transaction (sequence calls, `pg_notify`, foreign functions, …).

## Suggesting features

Open an issue describing the problem, the workflow you want, and which layer it
belongs to (adapter, analysis rule, index heuristic, CLI, report, integration).
[ROADMAP.md](ROADMAP.md) lists the intended direction; the architecture in
[docs/architecture.md](docs/architecture.md) describes extension points.

## Pull requests

1. Fork the repository and create a topic branch.
2. Add or update tests for the behaviour you change.
3. Run `python -m pyflakes src/planguard tests`, the unit tests and — when
   PostgreSQL is available — the integration tests.
4. Update the relevant docs (`README.md`, `docs/*.md`) and add an entry under
   `Unreleased` in `CHANGELOG.md`.
5. Describe in the PR what changed, why, how it was verified (commands and
   results), and any limitations or follow-ups.

### Coding standards

- Python 3.10+ syntax, `from __future__ import annotations`, type hints on
  public functions.
- Use the existing error hierarchy (`PlanGuardError` subclasses) with a clear
  message and, where helpful, a `hint=`.
- Pydantic v2 models for config and data crossing boundaries. Config sections
  use `extra="forbid"`; new config fields need a default and documentation.
- Keep database access behind `DatabaseAdapter`; keep analysis working on
  `PlanIR` and the shared models so other adapters can reuse it.
- Rollback-only measurement (`measure`, `explain(analyze=True)`) must stay
  rollback-only; committed `execute`/`execute_script` calls are only for
  isolated setup or explicit opt-in.
- SQL fingerprinting and baseline identity are stable contracts; treat changes
  to them as breaking.
- Match the style of the surrounding module; keep functions small and pure
  where practical, especially in `analysis/` and `sql/`.
- Add docstrings for new modules and non-obvious functions.
- Do not commit generated artifacts (`.planguard/`, `reports/`,
  `planguard-report.*` are gitignored).

### Commit messages

Use short imperative subjects with an optional body explaining the why, e.g.:

```
analysis: flag index scans that discard most rows

Adds the index_scan_many_filtered_rows diagnostic: when a plan's filter
removes more than 90% of rows returned by an Index Scan, emit a warning
with the filter and row counts as evidence.
```

### Adding a database adapter, diagnostic rule, index heuristic or report format

See the "Adding things" section of [docs/development.md](docs/development.md)
for checklists and the files to touch.

## Security

PlanGuard runs locally and never uploads data. If you find a security issue
(for example a way a crafted query/config causes unintended writes to a
non-isolated database, or DSN credentials leak into logs/reports), please
report it privately to the maintainers rather than opening a public issue with
exploit details. Redact credentials in all public reports and examples.

## License

By contributing you agree that your contributions are licensed under the MIT
License (see [LICENSE](LICENSE)).
