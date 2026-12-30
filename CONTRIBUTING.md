# Contributing to TraceImpact

Thanks for considering a contribution. TraceImpact is an open-source, local-first
PostgreSQL performance engineering platform; contributions of code, tests, docs,
fixtures, bug reports and design feedback are welcome. Participants are
expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Ground rules

- Be respectful and constructive; assume good intent.
- Keep changes focused; do not mix refactors with behaviour changes unless
  discussed first.
- Do not use mocks as substitutes for real functionality in product code.
  Tests may use doubles, and integration tests should exercise real
  PostgreSQL.
- Never mutate a non-isolated target database without explicit opt-in, and
  never auto-apply migrations. See [ADR 0002](docs/adr/0002-external-target-safety.md).
- Preserve local-first defaults: no mandatory telemetry, cloud account or
  hosted service; no new required dependency unless clearly justified.
- Redact credentials/DSNs/tokens in output, logs, reports and tests.
- Update docs and `CHANGELOG.md` with user-facing changes.

## Getting started

```bash
git clone <your-checkout-url> traceimpact
cd traceimpact
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,api]"
python -m pyflakes src/traceimpact tests
python -m pytest -o addopts="" -q -m "not integration"
```

Integration tests need a reachable PostgreSQL with `CREATEDB`:

```bash
# Linux/macOS
export TRACEIMPACT_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
# Windows PowerShell
$env:TRACEIMPACT_TEST_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/postgres"
python -m pytest -o addopts="" -q -m integration tests/integration
```

The integrations create and drop their own `traceimpact_it_*` databases; never
point them at a database server you do not own. `PLANGUARD_TEST_DATABASE_URL`
is also accepted as a legacy alias for `TRACEIMPACT_TEST_DATABASE_URL`.
Absolute paths from a config
file are resolved against the config directory, so all commands work from any
shell.

See [docs/development.md](docs/development.md) for the test map, repository
layout, module boundaries, extension points and demo instructions. Design
decisions are recorded as [ADRs](docs/adr/README.md).

## Ways to contribute

You do not need to write database internals to help:

- **Docs and runbooks:** fix unclear steps, add Windows/Linux/macOS examples,
  or improve error/troubleshooting pages.
- **Fixtures:** add realistic SQL/migration/plan fixtures with tests (for
  example a PostgreSQL pattern TraceImpact models incorrectly).
- **Diagnostics:** add a SQL anti-pattern or plan diagnostic with tests.
- **ORM extraction:** add a supported builder pattern *with* a runtime
  comparison where available, or add a refusal test for an ambiguous pattern.
- **Adapters / CI providers:** implement an extension against an existing
  interface.
- **Issues:** report bugs with `traceimpact doctor` output, redacted config and
  exit codes using the issue templates.

### Good first issues

These are scoped, testable starting points that fit the current architecture.
Open an issue (or comment on an existing one) before larger changes.

| Area | Starter task | Where to start |
|---|---|---|
| SQL patterns | Add a sqlglot AST anti-pattern rule plus unit test and docs table row. | `src/traceimpact/sql/patterns.py`, `tests/unit/test_sql_patterns.py` |
| Plan diagnostics | Add a plan-rule diagnostic with an evidence dict and fixture. | `src/traceimpact/analysis/diagnostics.py`, `tests/unit/test_diagnostics.py` |
| Index advisor | Improve composite-column ordering or add a coverage test for expression/partial indexes. | `src/traceimpact/analysis/index_advisor.py`, `tests/unit/test_index_advisor.py` |
| ORM extraction | Support another safe SQLAlchemy/Django/EF Core read pattern with a refusal test for the nearest ambiguous case. | `src/traceimpact/code_attribution/extractor.py`, `tests/fixtures/orm/` |
| Schema modeling | Add a DDL pattern fixture (partition bound, generated column, constraint detail) and assert catalog output. | `src/traceimpact/impact/catalog.py`, `src/traceimpact/sql/dependencies.py` |
| Benchmark reproducibility | Add a statistical edge-case test for sample sufficiency/noise/CI behaviour. | `src/traceimpact/analysis/statistics.py`, `tests/unit/test_reproducibility.py` |
| Onboarding | Improve a platform-specific next step or connection error hint with a test. | `src/traceimpact/discovery.py`, `tests/unit/test_onboarding.py` |
| Demo | Extend the e-commerce demo with another realistic query or migration scenario. | `demo/ecommerce/` |
| CI providers | Document or implement another provider behind the `CiProvider` interface. | `src/traceimpact/ci/`, `docs/ci-cd.md` |

### Future extension points

- **Database adapters:** implement `DatabaseAdapter` and a plan parser into
  `PlanIR`; register the factory in `adapters/__init__.py`. Analysis, storage
  and reporting consume `PlanIR`/shared models.
- **Diagnostic rules / SQL patterns / index heuristics:** see
  [docs/development.md](docs/development.md#adding-things).
- **Report formats:** add a renderer/template in `reporting/` and wire format
  names through `emit_report()`/`write_report()` and CLI choices.
- **Source languages:** extend `code_attribution/extractor.py`; mapping by qid
  and fingerprint is language-agnostic.
- **Fix candidate kinds:** extend `impact/candidates.py`, composition and
  verification safety rules together.
- **Metadata store:** mirror the `SQLiteStore` interface for a shared backend
  while keeping SQLite the zero-config default.
- **Module boundaries:** keep `sql/` and `analysis/` small and pure where
  practical; keep database access behind adapters; keep migration SQL
  unexecuted against external targets.

## Reporting bugs

Open an issue with the bug report template. Include:

- TraceImpact version (`traceimpact --version`), Python version, PostgreSQL version
  and OS;
- the command you ran and the `traceimpact.yml` section involved (redact
  credentials);
- the full error message / exit code, and the relevant report or JSON output
  (redact any sensitive SQL or data);
- whether `isolation.mode` was `scratch`, `docker` or `none`;
- `traceimpact doctor` output and the query's directives.

If a benchmark result looks wrong, include whether the query has side effects
outside a transaction (sequence calls, `pg_notify`, foreign functions, ...).
For security issues (unintended writes to a non-isolated database, credential
leakage), report privately to maintainers rather than opening a public issue
with exploit details.

## Suggesting features

Open an issue describing the problem, the workflow you want and which layer it
belongs to (adapter, SQL/schema modeling, analysis, benchmark/isolation, code
attribution, impact/verification, CI/reporting, onboarding/CLI, docs).
[ROADMAP.md](ROADMAP.md) lists the intended direction; the architecture in
[docs/architecture.md](docs/architecture.md) describes extension points. A
proposal that adds a hosted dependency needs a strong justification; optional,
local-first extensions are preferred.

## Pull requests

1. Fork the repository and create a topic branch.
2. Add or update tests for the behaviour you change (unit tests for logic,
   integration tests where PostgreSQL behaviour matters).
3. Run `python -m pyflakes src/traceimpact tests`, the unit tests and — when
   PostgreSQL is available — the integration tests.
4. Update the relevant docs (`README.md`, `docs/*.md`), and add an entry under
   `Unreleased` in `CHANGELOG.md`. Add an ADR for decisions affecting module
   boundaries, safety rules, public interfaces or stored data.
5. Fill in the PR template: what changed, why, how it was verified (commands
   and actual results), and any limitations or follow-ups. Label unverified
   environment coverage honestly.

### Coding standards

- Python 3.10+ syntax, `from __future__ import annotations`, type hints on
  public functions.
- Use the existing error hierarchy (`TraceImpactError` subclasses) with a clear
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
- Do not commit generated artifacts (`.traceimpact/`, `reports/`,
  `traceimpact-report.*` are gitignored).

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

TraceImpact runs locally and never uploads source code, SQL or plans. If you
find a security issue, report it privately to the maintainers. Redact
credentials in all public reports and examples.

## License

By contributing you agree that your contributions are licensed under the MIT
License (see [LICENSE](LICENSE)).
