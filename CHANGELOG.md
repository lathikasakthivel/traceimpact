# Changelog

All notable changes to TraceImpact (formerly PlanGuard) are documented in this file. Historical entries below use the original PlanGuard/`planguard` names; see the rename/migration notes in 0.5.0. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the
project uses [Semantic Versioning](https://semver.org/).

## [0.5.1] - 2026-12-30

Docker isolation and HypoPG/index-advisor hardening release. See
[docs/release/0.5.1-validation-report.md](docs/release/0.5.1-validation-report.md)
for the validation evidence and remaining environment limitations.

### Fixed

- **Docker isolation lifecycle:** containers are started without `--rm` so
  diagnostics (`docker logs`/`docker inspect`) survive startup and readiness
  failures, and are always force-removed in `finally` on success, exceptions
  and interruption. Startup, port-discovery and PostgreSQL-readiness waits are
  bounded and poll for early container exit. Errors include redacted
  diagnostics and actionable hints; the per-session PostgreSQL password is
  generated randomly, passed to `docker run` via the process environment
  (not the command line), and scrubbed from logs and exceptions.
- **Docker failure paths:** handles missing CLI/daemon, image pull/start
  failures, startup timeouts, missing container ids, port-wait timeouts,
  early container exits, readiness timeouts and cleanup failures without
  masking the original error. `isolation.keep` still keeps a ready container
  for debugging, but failed startups are always cleaned up.
- **Scratch isolation cleanup:** scratch databases are dropped on success and
  errors (including reconnect retry and redacted cleanup errors); the
  configured target database is never mutated.
- **HypoPG detection and lifecycle:** distinguishes server availability from
  installed state, never creates extensions on user databases (creation is
  allowed only in throw-away isolated databases), validates supported HypoPG
  1.x functions with actionable diagnostics, and always resets hypothetical
  indexes before/after `EXPLAIN` (closing the session if reset fails).
- **HypoPG API and EXPLAIN:** hypothetical index DDL is strictly parsed and
  validated as a single `CREATE INDEX`, and passed as a bound parameter to
  `hypopg_create_index()`. Unsupported access methods (GIN/GiST/SP-GiST) are
  rejected before reaching HypoPG. Added matched fresh before/after
  `EXPLAIN` capture (`explain_with_hypothetical_pair`), hypothetical index
  listing/reset helpers, and credential redaction on connection failures.
- **Index advisor verification:** composite, partial and expression
  candidates are generated where supported, verified with real before/after
  hypothetical plans, and reported truthfully: hypothetical indexes are never
  described as physical indexes, skipped/failed verification falls back to
  heuristics with explicit notes, and physical indexes are never created on
  user databases.
- **Docker diagnostics in `doctor` and advisor lifecycle:** `doctor` reports
  why Docker is unavailable and distinguishes HypoPG installed/available/not
  installed; adapter connections are always closed on errors.

### Added

- Unit coverage for Docker lifecycle/failure/timeout/cleanup/redaction and
  scratch cleanup, the HypoPG adapter lifecycle/API, and index DDL parsing.
- Live PostgreSQL integration coverage for HypoPG (`test_hypopg_postgres.py`)
  and live Docker isolation (`test_docker_isolation.py`), with required-mode
  environment switches (`TRACEIMPACT_REQUIRE_HYPOPG=1`,
  `TRACEIMPACT_REQUIRE_DOCKER=1`) that fail instead of skipping.
- Dedicated CI jobs for Docker isolation and PostgreSQL 16 + HypoPG using
  SHA-pinned actions and least-privilege `contents: read` permissions.

## [0.5.0] - 2026-12-24

Stage 5: application performance intelligence. TraceImpact now observes real
application request execution through opt-in Python instrumentation, detects
and quantifies N+1 query patterns from observed repeated queries with varying
bindings, maps queries to observed endpoints, correlates request and database
time, and compares before/after runtime captures with structural and timing
evidence. Research and feasibility assessments precede the implementation.
Final local acceptance testing (2026-12-29) completed with documented
limitations; see [docs/release/0.5.0-acceptance-report.md](docs/release/0.5.0-acceptance-report.md).
Live Docker/HypoPG validation, live GitHub/GitLab publishing, hosted CI and
PyPI publication remain unverified externally; this is an alpha release and
not a production-readiness claim.

### Renamed to TraceImpact

- **Brand and package identity:** the project is now **TraceImpact** —
  *Application & Database Performance Intelligence* — with the tagline
  *Trace every query. Understand every impact.* and workflow
  *Change → Impact → Evidence → Verification*. Package, distribution,
  import package, CLI, config, metadata directory and environment variables use
  the `traceimpact` spelling (`traceimpact`, `import traceimpact`,
  `traceimpact.yml`, `.traceimpact/traceimpact.db`, `TRACEIMPACT_*`). Git
  history and original commit ancestry are preserved in place.
- **Legacy compatibility:** `planguard` imports/CLI, legacy config and
  `.planguard/` discovery, `PLANGUARD_*` environment aliases, legacy
  `/* planguard:qid=... */` tags and `<!-- planguard:summary -->` markers remain
  supported with deprecation notices (planned removal no earlier than 1.0.0).
  The shim delegates to the canonical modules and CLI; no business logic is
  duplicated.
- **Non-destructive migration:** new `traceimpact migrate [--dir PATH]
  [--dry-run] [--json]` copies legacy config/state to canonical locations,
  rewrites known legacy defaults, never overwrites existing canonical files,
  never deletes originals and is idempotent. See [docs/migration.md](docs/migration.md).
- **API security hardening:** `traceimpact serve` remains loopback-first
  (`127.0.0.1:8765`); non-loopback binds require `--allow-remote` plus a 16+
  character `TRACEIMPACT_API_TOKEN` bearer token, CORS is disabled unless
  explicit non-wildcard origins are passed, trusted-host checks are enabled and
  API docs default off in remote mode.
- **Release workflow hardening:** GitHub Actions used by CI, the reusable gate
  workflow, the composite action and the release workflow are pinned to
  immutable commit SHAs, checkout steps use `persist-credentials: false`,
  workflow permissions are least-privilege, and the release workflow asserts
  the legacy shim/entry points and separates PyPI publishing/GitHub release
  behind explicit tags/environments. No tag, push or publish was performed
  during this migration.
- **Public repository identity:** the approved public home is
  `https://github.com/lathikasakthivel/traceimpact`; `pyproject.toml`, docs,
  templates, issue links, the generated config header and workflow examples use
  that URL (no `OWNER` / `<owner>` placeholders remain in current-facing files).
  Historical pre-approval notes remain in the migration/validation reports and
  pre-rename acceptance report.

### Added

- **Runtime observation (`traceimpact.runtime`):** `RuntimeRecorder` with
  `contextvars` request scopes, bounded per-capture requests/events,
  request-level sampling, opt-in source capture, failure isolation and
  per-capture random keyed binding tokens (HMAC-SHA256, truncated 16 hex).
  SQL is stored normalised only; parameter values, error messages, query
  strings and credentials are never stored.
- **Integrations:** SQLAlchemy engine instrumentation
  (`instrument_sqlalchemy`, `before_cursor_execute`/`after_cursor_execute`/
  `handle_error`, returns unsubscribe), PEP 249 connection/cursor proxy
  (`instrument_connection`), Django `execute_wrapper` helper
  (`django_execute_wrapper`, `django_instrumentation`), WSGI/ASGI middleware
  (`RuntimeMiddleware`, `ASGIRuntimeMiddleware`) and the generic
  `recorder.request(...)` scope. Optional frameworks are imported lazily and
  remain application dependencies.
- **Runtime analysis (`analyze_capture`):** request/endpoint summaries,
  query/endpoint map (`observed` vs `unattributed`), request/DB correlation,
  repeated-pattern classification (`batched`, `below_threshold`,
  `repeated_constant`, `inconclusive_repeat`, `n_plus_one` with
  high/medium/low confidence) and N+1 quantification (occurrences, redundant
  executions, redundant observed DB time, share of DB time, evidence, reasons).
- **Before/after comparison (`compare_captures`):** endpoint-level verdicts
  (`improved`, `regressed`, `mixed`, `unchanged`, `inconclusive`,
  `not_comparable`) from structural changes (queries/request, N+1
  occurrences) and timing changes (DB time/request, request-latency
  median/p95) only when both captures meet `min_requests`; environment,
  service, platform, sampling, truncation and small-sample warnings.
- **CLI:** new `traceimpact runtime` group with `runtime analyze` (file or
  `stored:LABEL`/`--stored`, `--save-label`, `--format`, `-o`,
  `--min-repetitions`, `--min-distinct-bindings`) and `runtime compare`
  (files or `stored:LABEL`, `--min-requests`, `--format`, `-o`,
  `--fail-on-regression` exiting `10` on `regressed`/`mixed`).
- **Storage:** additive `runtime_captures` SQLite table created with
  `CREATE TABLE IF NOT EXISTS` on store open; `save_runtime_capture`,
  `get_runtime_capture`, `get_runtime_capture_by_label`,
  `get_runtime_analysis`, `list_runtime_captures`, `delete_runtime_capture`,
  `runtime_stats`. Existing 0.4.0 databases and `stats()` shape unchanged.
- **Config:** optional `runtime` config section (`service`, `environment`,
  `sample_rate`, `max_events`, `max_requests`, `capture_source`,
  `min_repetitions`, `min_distinct_bindings`,
  `min_requests_for_comparison`); existing configs load unchanged.
- **Shared literal redaction:** hardened SQL literal redaction in
  `traceimpact.sql.parser` (`redact_sql_literal`) now covers dollar-quoted,
  prefixed (`E''`, `B''`, `X''`, `U&''`, `N''`), standard strings, numbers and
  placeholders, and is shared with runtime normalization; parser fallback
  handles nested block comments, line comments and unterminated literals.
- **Demo:** `demo/ecommerce/scripts/runtime_demo.py` and
  `ORMRepository.customer_orders_batched` (selectin-loaded batched variant)
  demonstrating real SQLAlchemy runtime N+1 capture, analysis, fix and
  comparison on the seeded demo database.
- **Documentation:** `docs/research/stage-5-competitive-analysis.md`,
  `docs/research/stage-5-technical-feasibility.md`,
  `docs/stage-5-implementation-report.md`, `docs/security.md`,
  `docs/adr/0006-runtime-capture-and-analysis.md`; updated README, CLI,
  configuration, architecture, development, ORM support, project status and
  demo runbook.
- **Tests:** unit suites for runtime recorder/models, analyzer, comparison,
  capture I/O, storage, integrations and CLI (`test_runtime_*.py`), extended
  demo consistency tests and live PostgreSQL integration tests for DB-API,
  SQLAlchemy and optional Django instrumentation.

### Changed

- Version metadata to `0.5.0`.
- Parser literal redaction supports more literal/comment forms and shares the
  implementation with runtime SQL normalization.
- `demo/ecommerce/repository.py` adds the batched ORM method alongside the
  deliberate N+1 loop.

### Fixed

- DB-API proxy no longer records a bogus parameter binding when a cursor is
  executed without parameters (or via `executemany`) — bindings are recorded
  as `None` / zero in that case.
- Added an absolute timing noise floor (`thresholds.min_latency_delta_ms`,
  default `1.0` ms) so sub-floor latency jitter does not produce false timing
  regressions; plan/buffer signals are unchanged. Verification residual/error
  rows now report baseline-relative diagnosis coherently.
- Canonicalized view definitions structurally so PostgreSQL 13–15 deparser
  differences (column qualification/padding/casts) do not cause false
  `view_changed` drift against PostgreSQL 16 expectations.
- `gate --format json` now writes exactly one JSON object/array to stdout
  (report-written notices are suppressed in JSON mode while report files are
  still written); CLI error, hint and regression-count messages now go to
  stderr so failing JSON commands (exit `10`) also keep stdout parseable.
- Runtime normalization is cached (bounded 512-entry cache keyed by SHA-256 of
  raw SQL, never retaining raw SQL/literals), reducing default `record_query`
  overhead from ~2.7 ms to ~0.08 ms in the local benchmark.
- CI provider error payloads and transport exceptions redact the configured
  token; the shared HTTP transport refuses cross-origin redirects.
- DSN masking covers quoted keyword-DSN passwords and URI `password=` query
  parameters; doctor output uses the shared masker.
- Runtime CLI tests are compatible with Click 8.1–8.5 without pinning Click.

### Deferred / unverified

- Production proxy/packet capture, captured-parameter workload replay,
  automatic SQL/ORM patch generation, static endpoint/call-graph inference,
  OpenTelemetry import/export, EF Core/Npgsql runtime instrumentation,
  multi-service dependency graphs, automatic bisection and per-pattern N+1
  allow-lists are not implemented.
- Live Docker isolation, HypoPG verification, live GitHub/GitLab publishing,
  GitHub-hosted CI/actions, and PyPI trusted publishing were not executable in
  the local acceptance environment and remain unverified externally; see
  [docs/release/0.5.0-public-release-checklist.md](docs/release/0.5.0-public-release-checklist.md).
- Docker isolation, HypoPG paths, live GitHub/GitLab publishing, GitHub-hosted
  CI workflows, PyPI trusted publishing, non-Windows/non-Python-3.13 runs and
  PostgreSQL 13–15 remain unverified in this environment and stay in the
  deferred acceptance checklist.
- Runtime capture has no automatic retention/pruning; captures are metadata
  artifacts and must be handled as internal data.

## [0.4.0] - 2026-12-23

Stage 4: realistic ORM validation and conservative extraction, advanced
PostgreSQL schema/dependency modeling with explicit uncertainty, reproducible
benchmarks with profiles and environment metadata, onboarding/diagnostics,
a deterministic e-commerce demo, contributor experience (ADRs, templates,
roadmap) and an evidence-based competitive analysis. Final end-to-end
acceptance testing and production-readiness sign-off remain pending.

### Added

- **ORM validation and extraction:** SQLAlchemy/Django/EF Core fixture suites
  under `tests/fixtures/orm/` and `docs/orm-support.md`. The conservative
  extractor reconstructs representative SQL for common SQLAlchemy
  `select()`/`query()` patterns (boolean expressions, `in_`, `select_from`,
  aggregate wrappers, joins, grouping/having, ordering, pagination), Django
  lookups/projections/slicing and EF Core raw/interpolated/LINQ patterns, and
  refuses untranslatable constructs instead of guessing. Runtime compile
  comparisons validated SQLAlchemy 2.0.38 and optional Django 6.0.11 locally;
  an EF Core 10.0.8 runtime probe was observed manually.
- **Advanced PostgreSQL schema modeling:** catalog/parser/introspection now
  model complex `CREATE/ALTER TABLE`, composite/partial/expression/covering
  indexes, FK actions/constraints, generated columns, partitioned tables,
  views/materialized views, sequences and dependencies. Renames rewrite
  predicates/expressions/includes/constraints/generated expressions without
  touching string literals. `SchemaCatalog.notes` surfaces unsupported/dynamic
  procedural SQL and conditional guards; dependency extraction separates
  confirmed `columns` from `inferred_columns` with parse status; drift
  normalizes predicates/expressions/partition bounds and reports notes.
  Realistic history fixtures live under `tests/fixtures/migrations/history/`.
- **Reproducible benchmarks:** named profiles (`quick` 5/1, `standard` 20/3,
  `thorough` 50/10) with CLI > profile > config precedence; `benchmarks.profile`
  and `benchmarks.cache_mode` (`warm` default, `cold` via `DISCARD ALL`,
  session-cold only) accepted by benchmark/analyze/compare/gate/check;
  environment metadata stored in `run.metadata["environment"]`; CV/noise
  detection, sample-sufficiency/inconclusive reporting, bootstrap confidence
  intervals, environment comparability checks and plan-vs-timing signal
  separation in regression findings.
- **Onboarding and diagnostics:** `validate_database_url()` accepts/normalizes
  PostgreSQL URL spellings (including driver suffixes and Unix-socket host
  query) and rejects invalid/non-PostgreSQL URLs with exit `2` and masked
  credentials; `connection_failure_hint()` maps common PostgreSQL errors to
  guidance; `init` prints platform-aware (PowerShell/POSIX) next steps;
  `doctor` reports platform, config, benchmark policy, URL source/connectivity,
  extensions, Docker, git, store, query files, migrations and seed assets;
  `scan --db` validates the override.
- **E-commerce demo:** `demo/ecommerce/` with six related tables, FKs/checks,
  base/regression/fix migrations, deterministic `seed.py`, `queries.sql`
  (7 queries / 12 measured variants), `models.py` and `repository.py` (raw SQL
  + SQLAlchemy ORM, parameter sweeps, inefficient patterns, deliberate N+1
  example), healthy/regression configs, optional `setup_demo_db.py` and a
  runbook. Static consistency tests in `tests/unit/test_demo_ecommerce.py`.
- **Contributor experience:** `CODE_OF_CONDUCT.md`, issue and pull-request
  templates, `docs/adr/` architecture decision records, contributor roadmap
  and good-first-issues in `CONTRIBUTING.md`, updated architecture/development
  docs, and `docs/research/stage-4-competitive-analysis.md`.
- **Tests:** unit tests for schema modeling, reproducibility, ORM validation,
  onboarding and demo assets; `tests/integration/test_stage4_postgres.py`
  covering advanced schema introspection/drift and benchmark environment/cache
  metadata locally.

### Changed

- Version metadata to `0.4.0`.
- `traceimpact doctor` and `traceimpact init` produce richer, platform-aware
  diagnostics; invalid PostgreSQL URLs fail fast with exit code `2`.
- Benchmark runs record profile/cache/environment metadata; comparisons flag
  incompatible environments and report uncertainty explicitly.
- Schema drift/impact reports surface catalog uncertainty notes and inferred
  columns without counting them as confirmed columns.

### Deferred / unverified

- Docker isolation, HypoPG paths, live GitHub/GitLab publishing, GitHub-hosted
  CI workflows, PyPI trusted publishing, non-Windows/non-Python-3.13 runs,
  PostgreSQL 13–15 and automatic N+1 quantification were not validated in this
  environment and remain in the deferred acceptance checklist.

## [0.3.0] - 2026-12-23

Stage 3: live schema introspection and drift detection, dynamic/conditional
migration analysis, deeper ORM/C# SQL extraction, multi-fix composition,
lock/throughput-aware verification, GitLab CI publishing and frictionless
packaging/release automation. Final end-to-end acceptance testing and
production-readiness sign-off remain pending.

### Added

- **Live schema introspection and drift:** `DatabaseAdapter.introspect_catalog()`
  with PostgreSQL tables, columns, constraints and indexes; `traceimpact drift`
  compares the migration-defined catalog with a live schema and reports
  missing/extra objects, type changes and constraint differences. Supports
  `--schema`, `--migration`, `--replay` (apply migrations in an isolated
  scratch/docker database and introspect that instead of the target), JSON/file
  output, `--no-fail`, and exits `10` when drift is detected. Live named
  constraints generated by PostgreSQL are ignored to avoid false positives.
- **Dynamic/conditional migration analysis:** `impact/dynamic.py` analyses
  procedural/dynamic migration bodies (DO blocks, IF/ELSIF/ELSE/WHEN guards,
  EXECUTE) and records dynamic/conditional notes and fields on catalog/schema
  changes, attributing each DDL/EXECUTE statement to its nearest guard.
- **Deeper ORM and C# extraction:** representative PostgreSQL SQL is
  reconstructed for SQLAlchemy `select()`/`query()`, Django QuerySet slicing,
  and EF Core LINQ chains; C# extraction recognises EF Core raw/interpolated
  SQL and LINQ chains. Construction is conservative: untranslatable
  projections, filters, joins, ordering, grouping, limits/offsets, `Q` objects,
  unknown lookups, relation traversal, annotation, interpolated-string
  predicates and unparseable/unsupported LINQ calls return no SQL rather than
  misleading SQL. `code.languages` accepts `csharp` (aliases `c#`, `cs`,
  `dotnet`, `efcore`); `scan`/`init` detect C#/.NET projects and add `csharp`
  to generated configs.
- **Multi-fix composition:** `impact/composition.py` combines candidate fixes,
  detects incompatible/redundant members, reports interactions, warnings and
  combined SQL; `traceimpact impact compose <candidate-ids...>` prints or emits
  JSON and exits `10` for incompatible compositions; `traceimpact verify` accepts
  repeated `--candidate` and verifies the composed fix.
- **Lock/throughput-aware verification:** static PostgreSQL DDL lock/rewrite
  risk assessment (lock mode, blocked reads/writes/DDL, rewrite, risk,
  recommendation) and an empirical isolated DDL lock-contention probe
  (`--no-lock-probe` to disable) recorded in verification results. Concurrency
  probes now record throughput (QPS) before/after and flag throughput
  regressions in trade-offs; results render lock risks, probe output and
  throughput changes.
- **GitLab CI provider:** `traceimpact check` publishes a GitLab commit status
  and an idempotent merge-request summary note (marker
  `<!-- traceimpact:summary -->`) using stdlib HTTP; context detection from
  GitLab CI variables; `ci.provider` accepts `gitlab`; `TRACEIMPACT_GITLAB_TOKEN`
  (or `GITLAB_TOKEN`/`GL_TOKEN`) supplies the token. GitHub and GitLab share a
  stdlib HTTP transport module.
- **Packaging and release:** dynamic version from `traceimpact.version`
  (`0.3.0`), PEP 639 license metadata (`License-Expression: MIT`,
  `license-files`), reporting templates and `LICENSE` shipped in the wheel,
  `python -m traceimpact` entry point, and `.github/workflows/release.yml`:
  tag/version assertion, `python -m build`, `twine check`, wheel content and
  entry-point checks, clean-environment wheel install smoke tests on
  Ubuntu/Windows/macOS × Python 3.10/3.13, PyPI trusted publishing
  (`pypa/gh-action-pypi-publish`), and an optional GitHub release.
- **Tests:** `test_schema_drift.py`, `test_dynamic_sql.py`,
  `test_orm_extraction.py`, `test_composition.py`, `test_locks.py`,
  `test_gitlab_ci.py`, `test_cli_stage3.py`,
  `tests/integration/test_stage3_postgres.py` (live PostgreSQL introspection,
  drift/CLI exit codes, replay without mutating the target, lock probe
  contention, composed verification and concurrency throughput), plus extended
  `test_verify.py`, `test_api.py` and `test_code_attribution.py`.

### Changed

- `traceimpact verify` now reports DDL lock risks, probe results and
  throughput-aware concurrency trade-offs; `--candidate` is repeatable and
  composes candidates.
- `check` publishes to GitLab (commit status + idempotent MR note) when GitLab
  CI context and a token are present; `ci.provider` accepts `auto|github|gitlab|
  local|none` and `ci.check_name` names the GitLab status as well.
- Default generated configs add `csharp` to `code.languages` for C#/.NET
  projects.
- Version bumped to `0.3.0` in package metadata, `traceimpact version`, API and
  docs.

### Fixed

- SQL schema-change parsing handles sqlglot inline `ColumnConstraint` nodes.
- Migration source reading strips a UTF-8 BOM, so BOM-prefixed migration files
  parse correctly.
- Live drift output masks passwords present in the DSN.

## [0.2.0] - 2026-12-23

Stage 2: zero-friction onboarding, persistent change-impact analysis,
counterfactual fix verification and PR-aware CI reporting, on top of the 0.1.0
core. Final end-to-end acceptance testing and production-readiness sign-off
remain pending.

### Added

- **Discovery/onboarding:** `traceimpact scan` (read-only project/framework/SQL/
  embedded-SQL/migration/seed/DB-URL discovery, optional `--check-db` probe,
  masked DSNs) and rewritten `traceimpact init` that generates a tailored
  `traceimpact.yml`, auto-exports embedded Python SQL to
  `queries/discovered.sql`, and falls back to `queries/example.sql`.
  Framework/ORM detection: Django, Flask, FastAPI, SQLAlchemy, Alembic, Prisma,
  TypeORM, Sequelize, Knex, Drizzle, node-postgres, Rails, Go SQL.
- **Change-impact engine:** `traceimpact impact analyze|list|show|candidates|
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
- **Counterfactual verification:** `traceimpact verify` measures target queries
  before/after a fix in isolation, compares both states against the stored
  baseline, classifies per-query resolution/introduction, reports storage
  estimates/actual `pg_relation_size`, optional empirical write cost
  (`--write-sql`) and concurrency probe (`--concurrency`), and persists the
  verdict + candidate status (`resolved|partially_resolved|not_resolved|worse|
  inconclusive`). External mode (`--allow-external`) is limited to reversible
  `CREATE INDEX`/`ANALYZE`, refuses `IF NOT EXISTS` when the index exists and
  drops created indexes.
- **PR-aware CI:** `traceimpact check` (changed-query selection from migrations/
  SQL/Python code, baseline comparison, reports, exit `10` on policy failure);
  provider-neutral `traceimpact/ci/` layer with GitHub Checks API + idempotent PR
  comment (`<!-- traceimpact:summary -->`, stdlib `urllib`), local/no-op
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
- `traceimpact compare` exits with the comparison that actually failed the
  `--fail-on` policy when multiple dataset sizes are compared.
- Demo configs use 40 iterations / 8 warmup; the healthy demo gates on
  `critical` (sub-millisecond queries on laptops jitter), the regression config
  gates on `warning`.
- `index recommend` captures plans and introspects existing indexes inside the
  configured isolation environment; `index test` populates storage estimates
  from live relation stats and applies heuristic write overhead when no
  `--write-sql` is supplied.
- Integration tests default to `postgresql://postgres@localhost:5432/postgres`
  for `TRACEIMPACT_TEST_DATABASE_URL`; mutating tests use throw-away databases.
- Version bumped to `0.2.0` across package metadata, `traceimpact version` and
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
- `traceimpact init --force` without `--database-url` no longer carries over a
  stale database URL from the old config.
- `traceimpact check --format json` / `--no-json` option handling fixed.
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

- **Core:** `traceimpact` CLI (`init`, `analyze`, `benchmark`, `compare`,
  `gate`, `report`, `baseline list|save|show|delete|export|import`,
  `index recommend|test`, `workload profile|replay`, `code extract|map`,
  `doctor`, `serve`, `version`), `traceimpact.yml` configuration with env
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
- **API:** optional FastAPI app (`traceimpact serve`) for baselines, runs,
  comparisons, reports, analyze/compare/explain.
- **Demo:** e-commerce schema with intentional missing indexes, simulated
  regression migration, fix migration, seed generator, queries, app and two
  configs.
- **Tests:** unit suite (SQL, plans, statistics, regression, diagnostics,
  causality, index advisor, benchmark, isolation, storage, reporting, code
  attribution, CLI, API) and live PostgreSQL integration suite.
- **License:** MIT.

[Unreleased]: https://github.com/lathikasakthivel/traceimpact/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/lathikasakthivel/traceimpact/releases/tag/v0.5.0
[0.4.0]: https://github.com/lathikasakthivel/traceimpact/releases/tag/v0.4.0
[0.3.0]: https://github.com/lathikasakthivel/traceimpact/releases/tag/v0.3.0
[0.2.0]: https://github.com/lathikasakthivel/traceimpact/releases/tag/v0.2.0
[0.1.0]: https://github.com/lathikasakthivel/traceimpact/releases/tag/v0.1.0
