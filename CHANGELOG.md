# Changelog

All notable changes to PlanGuard are documented in this file. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Documentation set: `README.md`, `docs/architecture.md`, `docs/cli.md`,
  `docs/configuration.md`, `docs/ci-cd.md`, `docs/demo.md`,
  `docs/development.md`, `docs/project-status.md`, `CONTRIBUTING.md`,
  `ROADMAP.md`.
- GitHub Actions composite action (`action.yml`) and reusable gate workflow
  (`.github/workflows/planguard-gate.yml`), plus repository CI
  (`.github/workflows/ci.yml`) covering unit tests on Python 3.10–3.13,
  PostgreSQL integration tests and the demo end-to-end.
- Unit tests for gate failure-policy precedence (`--fail-on` > `ci.fail_on` >
  `thresholds.gate_fail_on`), strict config key validation, optional
  `ci.fail_on`, and `benchmarks.parameter_sweep: false`.

### Changed

- Configuration now rejects unknown keys (`extra="forbid"` on every config
  section) so typos fail with exit code `2` instead of being silently ignored.
- `benchmarks.parameter_sweep: false` now actually limits each query to its
  first parameter set.
- `ci.fail_on` is optional and falls back to `thresholds.gate_fail_on`; the
  generated config template shows it commented out.
- `planguard compare` exits with the comparison that actually failed the
  `--fail-on` policy when multiple dataset sizes are compared.
- Demo configs use 40 iterations / 8 warmup; the healthy demo gates on
  `critical` (sub-millisecond queries on laptops jitter), the regression config
  gates on `warning`.
- `index recommend` captures plans and introspects existing indexes inside the
  configured isolation environment; `index test` populates storage estimates
  from live relation stats and applies heuristic write overhead when no
  `--write-sql` is supplied.
- Integration tests default to `postgresql://postgres@localhost:5432/postgres`
  for `PLANGUARD_TEST_DATABASE_URL`; mutating tests use throw-away databases.

### Removed

- Unused config fields `database.read_only_benchmarks` and `ci.format`
  (gate writes all three report formats unless disabled with
  `--no-html`/`--no-json`/`--no-markdown`).

### Fixed

- Error messages, hints and index notes printed through `rich` are now escaped,
  so SQL or query names containing square brackets (for example the list of
  failing queries in a gate failure) are printed literally instead of being
  interpreted as console markup.

## [0.1.0] - 2026-12-21

First alpha implementation: complete feature set implemented and internally
validated; final end-to-end acceptance testing pending.

### Added

- **Core:** `planguard` CLI (`init`, `analyze`, `benchmark`, `compare`,
  `gate`, `report`, `baseline list|save|show|delete|export|import`,
  `index recommend|test`, `workload profile|replay`, `code extract|map`,
  `doctor`, `serve`, `version`), `planguard.yml` configuration with env
  expansion, stable exit codes and domain error hierarchy.
- **SQL:** statement splitter, query directives (`name`, `description`,
  `params`, `params-json`, `param-set`, `param`, `tag`), `:name` placeholder
  translation, sqlglot normalisation and shared fingerprints, `qid` tags,
  13 SQL anti-pattern checks, dependency extraction and schema-change parsing.
- **Plans and adapters:** database-agnostic `PlanIR`, PostgreSQL JSON plan
  parser, `DatabaseAdapter` interface and PostgreSQL adapter (`explain`,
  rollback-only `measure`, catalog introspection, `measure_write_cost`,
  HypoPG `explain_with_hypothetical`).
- **Benchmarking:** warmup/iterations/concurrency executor with outlier
  trimming, parameter sweeps, dataset scaling, scratch/Docker/none isolation,
  migrations + seed script/SQL preparation, safe non-isolated defaults
  (`setup_target` off).
- **Analysis:** plan-rule diagnostics, plan diff, weighted regression score
  with Welch's t-test, Mann-Whitney U and Cohen's d, layered causality
  diagnosis with operator attribution, index advisor (composite/single/trigram
  GIN, coverage, redundancy, HypoPG, write cost) and isolated index testing.
- **Storage:** SQLite metadata store, content-addressed baselines with label
  bindings, runs, comparisons, reports, JSON export/import.
- **Reporting:** terminal, Markdown, self-contained HTML and JSON reports.
- **Workload intelligence:** `pg_stat_statements` profiling and concurrent,
  isolated, rollback-only replay with filtering of non-replayable statements.
- **Code attribution:** Python SQL extractor (raw DB-API, SQLAlchemy `text()`,
  Django `objects.raw()`, generic helpers, ORM builders) and qid/fingerprint
  mapping; diff attribution as a library API.
- **API:** optional FastAPI app (`planguard serve`) for baselines, runs,
  comparisons, reports, analyze/compare/explain.
- **Demo:** e-commerce schema with intentional missing indexes, simulated
  regression migration, fix migration, seed generator, queries, app and two
  configs.
- **Tests:** unit suite (SQL, plans, statistics, regression, diagnostics,
  causality, index advisor, benchmark, isolation, storage, reporting, code
  attribution, CLI, API) and live PostgreSQL integration suite.
- **License:** MIT.

[Unreleased]: https://github.com/planguard/planguard/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/planguard/planguard/releases/tag/v0.1.0
