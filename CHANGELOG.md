# Changelog

All notable changes to PlanGuard are documented in this file. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## [0.2.0] - 2026-12-23

Stage 2: zero-friction onboarding, persistent change-impact analysis,
counterfactual fix verification and PR-aware CI reporting, on top of the 0.1.0
core. Final end-to-end acceptance testing and production-readiness sign-off
remain pending.

### Added

- **Discovery/onboarding:** `planguard scan` (read-only project/framework/SQL/
  embedded-SQL/migration/seed/DB-URL discovery, optional `--check-db` probe,
  masked DSNs) and rewritten `planguard init` that generates a tailored
  `planguard.yml`, auto-exports embedded Python SQL to
  `queries/discovered.sql`, and falls back to `queries/example.sql`.
  Framework/ORM detection: Django, Flask, FastAPI, SQLAlchemy, Alembic, Prisma,
  TypeORM, Sequelize, Knex, Drizzle, node-postgres, Rails, Go SQL.
- **Change-impact engine:** `planguard impact analyze|list|show|candidates|
  delete`; versioned schema catalog from ordered migrations, catalog diffing
  (recovering dropped-index table/columns/definition, type changes,
  constraints, renames), migration planning relative to base ref/explicit
  files/latest, attribution of migration/SQL/Python changes to queries with
  reasons, source references, affected objects and re-benchmarking priority,
  fix candidates (`restore_index`, `create_index`, `analyze`) with
  deterministic ids.
- **Persistence:** SQLite tables `impacts`, `fix_candidates`, `verifications`;
  content-addressed impact ids; re-saving preserves candidate verification
  status; API endpoints for impacts, candidates, verifications and
  `POST /api/v1/impact/analyze`.
- **Counterfactual verification:** `planguard verify` measures target queries
  before/after a fix in isolation, compares both states against the stored
  baseline, classifies per-query resolution/introduction, reports storage
  estimates/actual `pg_relation_size`, optional empirical write cost
  (`--write-sql`) and concurrency probe (`--concurrency`), and persists the
  verdict + candidate status (`resolved|partially_resolved|not_resolved|worse|
  inconclusive`). External mode (`--allow-external`) is limited to reversible
  `CREATE INDEX`/`ANALYZE`, refuses `IF NOT EXISTS` when the index exists and
  drops created indexes.
- **PR-aware CI:** `planguard check` (changed-query selection from migrations/
  SQL/Python code, baseline comparison, reports, exit `10` on policy failure);
  provider-neutral `planguard/ci/` layer with GitHub Checks API + idempotent PR
  comment (`<!-- planguard:summary -->`, stdlib `urllib`), local/no-op
  fallback, `ci.provider`/`check_name`/`publish_check`/`publish_comment`/
  `changed_queries_only` config; composite action and reusable workflow
  default to `mode: check` with `checks: write`/`pull-requests: write`.
- **Config:** `.env` loading before `${VAR}` expansion (never overrides
  existing environment variables).
- **Tests:** `test_discovery.py`, `test_ci.py`, `test_impact.py`,
  `test_verify.py`, `test_cli_stage2.py`, extended `test_api.py`, and
  `tests/integration/test_stage2_postgres.py` (live PostgreSQL impact →
  candidate → verify, CLI `check` with a simulated git regression migration,
  external safety).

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
- Version bumped to `0.2.0` across package metadata, `planguard version` and
  the API.

### Removed

- Unused config fields `database.read_only_benchmarks` and `ci.format`
  (gate writes all three report formats unless disabled with
  `--no-html`/`--no-json`/`--no-markdown`).

### Fixed

- Error messages, hints and index notes printed through `rich` are now escaped,
  so SQL or query names containing square brackets (for example the list of
  failing queries in a gate failure) are printed literally instead of being
  interpreted as console markup.
- `planguard init --force` without `--database-url` no longer carries over a
  stale database URL from the old config.
- `planguard check --format json` / `--no-json` option handling fixed.
- Git porcelain status parsing preserves the leading space of the first line
  (`.github/...` paths no longer become `github/...`); path normalisation keeps
  leading dots.
- `impact analyze` with explicit changed files does not fall back to analysing
  the latest migration; no-changed-migration analysis keeps a non-empty schema
  version.
- sqlglot parse warnings are suppressed during SQL parsing/dependency
  extraction.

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

[Unreleased]: https://github.com/planguard/planguard/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/planguard/planguard/releases/tag/v0.2.0
[0.1.0]: https://github.com/planguard/planguard/releases/tag/v0.1.0
