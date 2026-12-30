# Development guide

This document covers local setup, running the test suites, the repository
layout and the conventions used in the codebase.

## Requirements

- Python **3.10+**
- PostgreSQL **13+** for integration tests and the demo (16 recommended)
- Optional: Docker (to run a disposable PostgreSQL for tests), `hypopg`
  extension (hypothetical-index verification)

## Setup

```bash
git clone <your-checkout-url> traceimpact
cd traceimpact
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
python -m pip install -e ".[dev,api]"
traceimpact --version
```

The editable install exposes the `traceimpact` console script and makes
`src/traceimpact` importable for tests. The package uses a `src/` layout so tests
run against the installed package, not the working directory.

## Test suites

| Suite | Command | Needs PostgreSQL? |
|---|---|---|
| Unit tests | `python -m pytest -q -m "not integration"` | No |
| Integration tests | `python -m pytest -q -m integration tests/integration` | Yes |
| Docker isolation integration | `TRACEIMPACT_REQUIRE_DOCKER=1 python -m pytest -q -m integration tests/integration/test_docker_isolation.py` | No (needs Docker daemon + image) |
| HypoPG integration | `TRACEIMPACT_REQUIRE_HYPOPG=1 python -m pytest -q -m integration tests/integration/test_hypopg_postgres.py` | Yes (PostgreSQL with `hypopg` available) |
| Everything | `python -m pytest -q` | Integration tests skip if no database is reachable |
| Lint | `python -m pyflakes src/traceimpact tests` | No |
| Coverage | `python -m pytest --cov=traceimpact --cov-report=term-missing -m "not integration"` | No |

`pyproject.toml` registers the `integration` marker and sets `testpaths =
["tests"]`. Integration tests are marked with `pytestmark =
pytest.mark.integration` at module level, so `-m "not integration"` deselects
them even in a full run.

### Unit tests (`tests/unit/`)

| File | Covers |
|---|---|
| `test_config.py` | Config loading, env expansion, defaults, validation. |
| `test_sql_parser.py` | Statement splitting, directives, placeholders, normalisation, fingerprints, qid. |
| `test_sql_patterns.py` | SQL anti-pattern detection (sqlglot AST). |
| `test_sql_dependencies.py` | Table/column dependency extraction and schema-change parsing. |
| `test_plan_parser.py` | PostgreSQL JSON plan → `PlanIR` (fixtures in `tests/fixtures/`). |
| `test_plan_diff.py` | Structural plan comparison and scan-strategy ranking. |
| `test_statistics.py` | Latency summaries, IQR outliers, Welch's t-test, Mann-Whitney U, Cohen's d. |
| `test_diagnostics.py` | Plan-rule diagnostics and SQL pattern findings. |
| `test_causality.py` | Layered diagnosis and operator attribution. |
| `test_regression.py` | Scoring, severity, classification, `compare_run`. |
| `test_index_advisor.py` | Index candidate extraction, coverage, redundancy, write-cost heuristics. |
| `test_benchmark.py` | Executor, orchestrator, parameter expansion, seeding helpers, workload filtering. |
| `test_isolation.py` | DSN helpers and isolation provider selection/teardown. |
| `test_isolation_lifecycle.py` | Docker availability/timeout/error handling, session lifecycle/cleanup/keep semantics, startup/readiness/port failure diagnostics and redaction, scratch database cleanup/failure paths. |
| `test_hypopg_adapter.py` | HypoPG availability/installed status, isolated-only extension creation, version/function diagnostics, DDL validation, matched before/after EXPLAIN, reset/rollback and failure handling. |
| `test_index_ddl.py` | Safe single-statement `CREATE INDEX` parsing/validation and supported access methods. |
| `test_storage.py` | Content-addressed baseline ids, labels, runs, comparisons, reports. |
| `test_reporting.py` | Terminal/Markdown/HTML/JSON renderers. |
| `test_code_attribution.py` | Python SQL extractor, qid/fingerprint mapper, diff parsing. |
| `test_cli.py` | Click commands via `CliRunner` (exit codes, JSON output, files). |
| `test_cli_stage2.py` | `scan`, `init`, `check`, `impact` and `verify` CLI flows. |
| `test_discovery.py` | Project/framework/query/migration/seed discovery, config generation, DSN masking. |
| `test_ci.py` | PR context detection, provider resolution, GitHub Checks/comment publishing (stubbed transport), summaries. |
| `test_impact.py` | Schema catalogs and diffs, migration planning, impact analysis, fix candidates, persistence. |
| `test_verify.py` | Counterfactual verification verdicts, trade-offs, external safety, persistence, composed candidates, lock probe and concurrency throughput. |
| `test_verify.py` / `test_composition.py` | Multi-fix composition compatibility, redundancy, combined SQL and verify integration. |
| `test_schema_drift.py` | Live catalog introspection/drift comparison, replay drift and masking helpers. |
| `test_dynamic_sql.py` | Dynamic/conditional procedural migration guard analysis. |
| `test_locks.py` | Static PostgreSQL DDL lock/rewrite classifier and empirical probe helpers. |
| `test_gitlab_ci.py` | GitLab context detection, commit status/MR note publishing (stubbed transport), provider resolution. |
| `test_cli_stage3.py` | `version`/help surface, `python -m traceimpact`, `drift`, `impact compose` and composed `verify` CLI flows. |
| `test_orm_extraction.py` | SQLAlchemy/Django/EF Core SQL reconstruction, C# extraction and conservative refusals. |
| `test_orm_validation.py` | Static fixture vs. runtime-compiled SQL comparisons (SQLAlchemy real; Django optional via `PYTHONPATH`; EF Core probe documented in `docs/orm-support.md`). |
| `test_schema_modeling.py` | Advanced PostgreSQL DDL catalog modeling, normalization, identifier rewrite, constraints/indexes/views/partitions, migrations history fixtures. |
| `test_reproducibility.py` | Benchmark profiles/cache policy, environment metadata/comparability, noise/sample sufficiency, CI/uncertainty and plan-vs-timing regression separation. |
| `test_onboarding.py` | PostgreSQL URL validation/redaction, connection failure hints, platform-aware `init` next steps, wide `doctor` diagnostics. |
| `test_demo_ecommerce.py` | Static consistency checks for the `demo/ecommerce` configs, migrations, seed/queries, raw+ORM extraction, 7/7 code mapping and runtime demo assets. |
| `test_runtime_recorder.py` | Request scopes, context isolation, sampling, bounds/truncation, privacy (no raw params/literals/messages), binding-token determinism/opacity, error isolation, fallback SQL normalisation. |
| `test_runtime_analyzer.py` | Episodes of N+1 vs constant/batched/below-threshold/low-variation repeats, confidence rules, quantification, endpoint/query mapping, request correlation, sampling/truncation notes. |
| `test_runtime_compare.py` | Before/after verdicts, structural vs timing thresholds, min-request gating, warnings, evidence strings and comparison CLI payloads. |
| `test_runtime_capture.py` | Capture JSON write/load/round-trip, stored:LABEL resolution, invalid input errors, POSIX permission handling (skipped on Windows where not applicable). |
| `test_runtime_storage.py` | Additive `runtime_captures` persistence, save/get/list/delete, label replacement, analysis retrieval, existing `stats()` compatibility. |
| `test_runtime_integrations.py` | DB-API proxy, SQLAlchemy event hooks (fake engine), Django `execute_wrapper` (fake connection), WSGI/ASGI middleware attribution, patching of forwarded parameters/errors. |
| `test_runtime_cli.py` | `runtime analyze` / `runtime compare` help, terminal/JSON output, `--save-label`/`stored:`, thresholds, file output, exit codes (`0`, `2`, `8`, `10`). |
| `test_api.py` | FastAPI endpoints via `TestClient` (skipped if `fastapi` is not installed). |

Plan fixtures in `tests/fixtures/plan_*.json` are real PostgreSQL `EXPLAIN
(FORMAT JSON)` shapes (index scan, seq scan, nested loop, hash join, parallel
plan, sort spill, regressed/improved pair).

> Note: rich console output is not captured by click's `CliRunner`; CLI tests
> assert on exit codes, generated files and JSON printed to stdout.

### Integration tests (`tests/integration/`)

Integration tests exercise the real PostgreSQL adapter, isolation providers
and CLI end-to-end. They read the maintenance database URL from
`TRACEIMPACT_TEST_DATABASE_URL` (or the legacy alias
`PLANGUARD_TEST_DATABASE_URL`; default
`postgresql://postgres@localhost:5432/postgres`). The role must be allowed to
create databases, because each test creates and drops its own throw-away
`traceimpact_it_*` database.

```bash
# Start a disposable server (optional; any reachable PostgreSQL works)
docker run -d --name traceimpact-test-pg \
  -e POSTGRES_PASSWORD=postgres -p 55432:5432 postgres:16

# Linux/macOS
export TRACEIMPACT_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:55432/postgres

# Windows PowerShell
$env:TRACEIMPACT_TEST_DATABASE_URL = "postgresql://postgres:postgres@localhost:55432/postgres"

python -m pytest -q -m integration tests/integration
```

What is covered:

- `PostgresAdapter`: version, `EXPLAIN (ANALYZE, BUFFERS)`, `measure()` and
  rollback semantics, `execute()`/`execute_script()`, catalog introspection
  (`list_tables`, `list_indexes`, `relation_stats`), `has_extension`,
  `measure_write_cost` (before/after index creation inside a rolled-back
  transaction), HypoPG (skipped when `hypopg` is not installed).
- Isolation: `scratch` provider creates a database, applies migrations and seed
  through the orchestrator, and drops it afterwards.
- Orchestrator: migrations + seed, dataset sizes, `scratch` isolation, failed
  queries reported without aborting the run, `setup_target` safety behaviour.
- Regression pipeline: baseline from a run, comparison, gate failure and
  success.
- Workload: `replayable_entries` filters and `replay_workload` against an
  isolated database (requires `pg_stat_statements` for profiling; replay itself
  only needs the profile JSON).
- Index advisor + `test_index` against a live database: recommendations from
  live plans and catalog indexes, before/after measurement, heuristic and
  empirical write cost, `mode: none` refusing to touch the target without
  `allow_external`.
- CLI: `benchmark`, `compare`, `gate`, `baseline`, `index recommend`,
  `index test`, `code`, `report`, `doctor` through `CliRunner` against real
  throw-away databases.

`tests/integration/test_stage2_postgres.py` covers Stage 2 against live
PostgreSQL:

- impact analysis → restore-index candidate → `verify_fix` resolved in scratch
  isolation with write/storage/concurrency trade-offs, persisted candidate
  status and CLI `verify` exit `0`;
- CLI `check` with a simulated git regression migration: changed-query
  selection, report writing and exit `10`;
- external `--allow-external` reversible index fix and refusal of destructive
  fixes on a non-isolated target.

`tests/integration/test_stage3_postgres.py` covers Stage 3 against live
PostgreSQL:

- `introspect_catalog()` matches migration-defined tables/columns/indexes;
  drift detects a temporary index drop, CLI `drift` exits `10` and returns `0`
  after restoration;
- `drift --replay` compares against an isolated migration replay without
  mutating the target;
- the direct lock probe observes contention in an isolated scratch database and
  leaves no index or row changes behind;
- composed verification of two candidates on scratch persists statuses and lock
  probe evidence, measures concurrency=2 throughput, and leaves the base target
  untouched.

`tests/integration/test_stage4_postgres.py` covers Stage 4 against live
PostgreSQL:

- advanced PostgreSQL schema objects from `tests/fixtures/migrations/history`
  are applied in an isolated database, introspected and compared with the
  modelled catalog (zero drift on the base/regression revisions);
- benchmark environment metadata and warm vs. cold session cache-mode
  comparability are exercised in scratch isolation.

`tests/integration/test_stage5_postgres.py` covers Stage 5 against live
PostgreSQL (each test creates/drops its own `traceimpact_s5_*` database):

- real psycopg2 DB-API proxy instrumentation: `execute`, `executemany` and
  failing statements captured per request, literal/secret redaction in the
  capture and analysis JSON, error type recorded without message, N+1 finding
  with varying bindings, query↔endpoint map and per-request correlation;
- real SQLAlchemy 2.0.38 engine instrumentation through
  `instrument_sqlalchemy`: N+1 loop before vs batched query after, N+1 findings
  removed, structural evidence and `improved` comparison verdict;
- optional live Django 6.0.11 `connection.execute_wrapper` capture (skipped
  unless Django is importable on `PYTHONPATH`), recording normalised SQL,
  error-free queries and an unambiguous N+1 finding.

Tests that need optional extensions skip cleanly (`hypopg`), and the whole
module skips when the maintenance database is unreachable.

Runtime probes for Stage 4 ORM validation (not required dependencies):

- SQLAlchemy runtime comparison runs as part of `test_orm_validation.py` when
  SQLAlchemy is installed.
- Django comparison is optional: install Django into a scratch target outside
  the repository and prepend it to `PYTHONPATH`; tests skip when Django is
  absent.
- EF Core runtime `ToQueryString()` evidence was captured with a temporary
  .NET probe (EF Core 10.0.8 + Npgsql 10.0.2); commands and observed output are
  recorded in [orm-support.md](orm-support.md).

## Linting and static checks

```bash
python -m pyflakes src/traceimpact tests
python -m build            # build sdist + wheel (requires `pip install build`)
```

CI runs `pyflakes` on Python 3.10–3.13 and the unit tests on the same matrix.
`pyproject.toml` also contains `[tool.ruff]` and `[tool.mypy]` sections for
editors/optional local use; `ruff` and `mypy` are not part of the test
dependencies.

## Releasing

`pyproject.toml` reads the version dynamically from `src/traceimpact/version.py`
(PEP 440). To prepare a release:

1. Confirm the GitHub owner/repository identity (`lathikasakthivel/traceimpact`)
   still matches `pyproject.toml`, `.github/ISSUE_TEMPLATE/config.yml`,
   `src/traceimpact/config.py`, `README.md`, `CHANGELOG.md`, workflow examples
   and release docs.
2. Update `__version__` in `src/traceimpact/version.py`, `CHANGELOG.md` and docs.
3. Run `pyflakes src/traceimpact src/planguard tests`, the unit suite, the
   integration suite (with PostgreSQL), `python -m build` and `twine check
   dist/*`; inspect `dist/` and smoke-test clean-venv wheel/sdist installs
   including the deprecated `planguard` shim/entry point.
4. Commit, tag `vX.Y.Z` and push the tag **only after explicit owner approval**.
   `.github/workflows/release.yml` asserts the tag matches `__version__`,
   checks wheel metadata/entry points/legacy shim, runs clean-install smoke
   tests on Ubuntu/Windows/macOS across Python 3.10/3.13, publishes to PyPI
   using trusted publishing in the `pypi` environment, then creates a GitHub
   release in the `github-release` environment. All Actions are pinned to
   immutable commit SHAs and checkout uses `persist-credentials: false`.

**One-time PyPI setup:** register a pending/trusted publisher on PyPI for the
confirmed repository with workflow `release.yml`, environment `pypi` (or
configure a project-level trusted publisher in PyPI's publishing settings).
No API token is stored in the repository. A GitHub Actions environment named
`pypi` (optional required reviewers) and `github-release` should exist with
least-privilege access. The workflow has not yet run against GitHub/PyPI in
this environment; validate it with a TestPyPI pre-release first. Post-rename
local validation and the remaining external checks are recorded in
[docs/release/0.5.0-external-validation-report.md](release/0.5.0-external-validation-report.md),
the historical
[docs/release/0.5.0-acceptance-report.md](release/0.5.0-acceptance-report.md)
and
[docs/release/0.5.0-public-release-checklist.md](release/0.5.0-public-release-checklist.md).

## Repository layout

```
.
├── action.yml                      # GitHub composite action (root)
├── pyproject.toml
├── LICENSE                         # MIT
├── README.md
├── CHANGELOG.md / CONTRIBUTING.md / CODE_OF_CONDUCT.md / ROADMAP.md
├── .github/
│   ├── ISSUE_TEMPLATE/             # bug report, feature request, config
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/
│       ├── ci.yml                  # unit matrix, integration, demo end-to-end
│       ├── traceimpact-gate.yml      # reusable check/gate workflow (workflow_call)
│       └── release.yml             # tag/version check, build, PyPI trusted publishing
├── docs/                           # user and contributor documentation
│   ├── adr/                        # architecture decision records
│   └── research/                   # stage assessments and competitive analysis
├── demo/                           # Stage 2/3 demo project
│   └── ecommerce/                  # Stage 4 deterministic e-commerce demo app (schema, seed, raw+ORM, configs, runbook)
├── src/traceimpact/                  # package source (see docs/architecture.md)
└── tests/
    ├── conftest.py
    ├── fixtures/                   # EXPLAIN JSON, ORM, migration-history fixtures
    ├── unit/                       # fast, database-free tests
    └── integration/
        ├── test_postgres.py        # adapter, isolation, benchmark, gate, index, CLI
        ├── test_stage2_postgres.py # impact, verification, check
        ├── test_stage3_postgres.py # drift/replay, lock probe, composed verification/throughput
        └── test_stage4_postgres.py # advanced schema introspection/drift, benchmark metadata/cache
        └── test_stage5_postgres.py # runtime DB-API/SQLAlchemy/Django instrumentation, N+1 and comparison
```

## Contributor roadmap and good first issues

Start with [CONTRIBUTING.md](../CONTRIBUTING.md#good-first-issues) for scoped
starter tasks. The future extension points most useful to contributors are:

- **Database adapters:** implement `DatabaseAdapter` + `PlanIR` parser and
  register the factory; keep analysis on shared models.
- **Diagnostics/rules:** add plan rules in `analysis/diagnostics.py` or SQL
  anti-patterns in `sql/patterns.py` with a unit test and docs row.
- **ORM coverage:** add a supported safe pattern *and* a refusal test for the
  nearest ambiguous construct; record runtime comparison evidence when a
  framework is available.
- **Schema modeling:** add DDL fixtures for advanced PostgreSQL objects,
  confirm catalog output and drift normalization, and surface uncertainty as
  notes rather than guessing.
- **CI providers:** implement `CiProvider` and resolution from `ci.provider`;
  keep tokens out of reports and avoid network calls when unconfigured.
- **Runtime integrations:** add a helper in `runtime/integrations.py` that
  forwards only SQL, parameters count/keyed token, duration and error class to
  `RuntimeRecorder`; never store raw parameter values, messages, query strings
  or credentials.
- **Refactors:** split `cli/commands/core.py` gate/report helpers and share a
  prepared-isolation-database lifecycle helper between
  `benchmark/orchestrator.py` and `impact/verify.py`; enable `ruff`/`mypy` in
  CI once the baseline is clean.

Module-by-module responsibilities are described in
[architecture.md](architecture.md).

## Conventions

- **Typing:** `from __future__ import annotations` everywhere; public functions
  carry type hints. Pydantic v2 models are used for all data that crosses a
  boundary (config, plans, runs, baselines, reports, API payloads).
- **Errors:** raise subclasses of `TraceImpactError` (`ConfigurationError`,
  `ConnectionError`, `AdapterError` / `UnsupportedDatabaseError`,
  `PlanParseError`, `SqlParseError`, `BenchmarkError`, `IsolationError`,
  `StorageError`, `RegressionDetected`). Each carries a stable `exit_code`; the
  CLI group maps them to the exit codes in [cli.md](cli.md#exit-codes). Include
  a `hint=` when the user can fix the problem.
- **No mocks for product code:** production paths always talk to real
  PostgreSQL. Test doubles live only in unit tests; integration tests use
  throw-away databases.
- **Rollback safety:** `adapter.measure()` and `adapter.explain(analyze=True)`
  always roll back; `adapter.execute()` / `execute_script()` commit and are
  only used for DDL/setup inside isolated databases (or when the user
  explicitly opted in via `benchmarks.setup_target`).
- **Non-isolated safety:** any new command that prepares a database must go
  through the orchestrator/isolation layer and must not mutate a non-isolated
  target without explicit opt-in.
- **Config compatibility:** config models use `extra="forbid"` so typos fail
  fast. When adding a config field, give it a default and document it in
  `docs/configuration.md` and `default_config_yaml()`.
- **Stable identities:** fingerprints and baseline ids are hashes of
  normalised content. Changing normalisation or the baseline id inputs is a
  breaking change — update the tests and `CHANGELOG.md`.
- **Style:** follow the surrounding code; keep modules focused; prefer small
  pure functions in `analysis/` and `sql/` so they are easy to unit test.
- **Console output:** use the shared `rich` console from `cli/helpers.py` for
  human output and `print_json()` for machine output. Never print DSNs without
  masking the password.
- **Docs:** user-facing changes update `docs/`, `CHANGELOG.md` and, when
  relevant, the demo or README.

## Adding things

### A new diagnostic rule

Add a check in `analysis/diagnostics.py` returning `DiagnosticFinding(code=...,
severity=..., title=..., message=..., evidence=..., recommendation=...)`, call
it from `analyze_plan()`, add a unit test in `tests/unit/test_diagnostics.py`
and document the code in `docs/architecture.md`.

### A new SQL anti-pattern

Add an `add(code, title, message, severity=..., evidence=..., recommendation=...)`
call in `sql/patterns.py`; `analyze_sql()` automatically converts patterns to
`DiagnosticFinding`s. Add tests in `tests/unit/test_sql_patterns.py`.

### A new index heuristic

Extend `analysis/index_advisor.py` (`recommend_indexes` / `_build_recommendation`).
Coverage filtering, prefix dedupe, redundancy detection and write-cost
heuristics apply to candidates automatically. Add fixtures/tests in
`tests/unit/test_index_advisor.py` and, if it touches live catalog data, an
integration test.

### A new database adapter

1. Implement `DatabaseAdapter` (`adapters/base.py`) for the database, with a
   plan parser that produces `PlanIR`.
2. Register the factory in `adapters/__init__.py` under a new adapter key.
3. Add fixtures and unit tests for the plan parser and adapter helpers, plus
   integration tests gated on an environment variable for that database.
4. Document supported features and limitations.

The analysis, storage, reporting and CLI layers consume `PlanIR` and the shared
models, so they should not need database-specific changes.

### A new report format

Add a renderer and template in `reporting/` and wire the format name into
`emit_report()` / `write_report()` and the CLI `--format` choices.

## Running the demos locally

Stage 4 e-commerce demo (raw SQL + SQLAlchemy ORM, N+1 example, parameter
sweeps, regression/fix migrations, scratch isolation, drift, impact, compose,
verify, reports). From `demo/ecommerce/` with `TRACEIMPACT_DATABASE_URL` set:

```bash
traceimpact doctor --config traceimpact.yml
traceimpact scan --dir . --check-db
traceimpact benchmark --config traceimpact.yml --label main
traceimpact check --config traceimpact.yml --baseline main --all-queries --no-publish
traceimpact gate --config traceimpact-regression.yml --baseline main          # exit 10
traceimpact impact analyze --config traceimpact-regression.yml --migration migrations/002_regression.sql --no-code
traceimpact verify --config traceimpact-regression.yml --file migrations/003_fix.sql --no-lock-probe
traceimpact drift --config traceimpact.yml --replay --no-fail
traceimpact code map --config traceimpact.yml --json
```

Full runbook, expected results and honest limitations:
[demo/ecommerce/README.md](../demo/ecommerce/README.md).

Stage 5 runtime demo on the same seeded standalone database (SQLAlchemy
instrumentation, N+1 capture vs batched fix, analysis and comparison):

```bash
cd demo/ecommerce
python scripts/setup_demo_db.py --recreate --orders 1000
python scripts/runtime_demo.py --dsn <printed DEMO_DATABASE_URL> --requests 5
traceimpact runtime analyze reports/runtime/before.json
traceimpact runtime compare reports/runtime/before.json reports/runtime/after.json
```

The runtime script writes ignored capture files under `reports/runtime/`.
Query counts, N+1 findings and redundant executions are deterministic for
fixed data; millisecond timings are illustrative local measurements.

Original Stage 2/3 demo: see [demo.md](demo.md). The short version:

```bash
export TRACEIMPACT_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
cd demo
traceimpact benchmark --label main
traceimpact gate --baseline main
traceimpact gate --config traceimpact-regression.yml --baseline main   # exit 10
traceimpact impact analyze --config traceimpact-regression.yml --migration migrations/002_regression.sql --no-code
traceimpact verify --config traceimpact-regression.yml --file migrations/003_fix.sql
traceimpact check --config traceimpact-regression.yml --all-queries --no-publish
```

## Submitting changes

See [CONTRIBUTING.md](../CONTRIBUTING.md). In short: run `pyflakes`, the unit
tests and (when PostgreSQL is available) the integration tests; update docs
and `CHANGELOG.md`; keep commits focused and describe the behaviour change and
how it was verified.
