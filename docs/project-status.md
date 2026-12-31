# Project status

**Version:** `0.5.1` (alpha)
**State:** Stage 5 implementation, local acceptance testing (historical
pre-rename evidence), the TraceImpact rename/compatibility/migration and
security hardening, and the `0.5.1` Docker isolation/HypoPG hardening are
complete with documented limitations (`READY WITH DOCUMENTED LIMITATIONS`).
The public GitHub repository `https://github.com/lathikasakthivel/traceimpact`
is published on `main`. Docker isolation lifecycle/cleanup/diagnostics and
HypoPG detection/EXPLAIN/index-advisor verification were hardened and covered
by new unit and live integration tests; hosted CI runs a PostgreSQL 13-16
integration matrix plus dedicated required-mode jobs for live Docker isolation
and PostgreSQL 16 + HypoPG. See
[docs/release/0.5.1-validation-report.md](release/0.5.1-validation-report.md),
[brand migration report](brand/traceimpact-migration-report.md) and
[external validation report](release/0.5.0-external-validation-report.md).
Still unverified externally: live GitHub/GitLab provider publishing,
macOS/reusable-workflow/release-workflow execution, PostgreSQL 13?15 with
HypoPG installed (13?15 core integration is exercised without HypoPG locally),
tag/GitHub release and PyPI publication; those require explicit owner approval.
See [docs/release/0.5.0-acceptance-report.md](release/0.5.0-acceptance-report.md),
[docs/release/0.5.0-public-release-checklist.md](release/0.5.0-public-release-checklist.md)
and [docs/release/0.5.0-release-notes.md](release/0.5.0-release-notes.md).

This document is the honest inventory of what is implemented, what is
deliberately deferred, and what is known to be weak or unverified. Nothing in
this repository should be read as a production-readiness claim until the
remaining external checks in the public release checklist have been executed
and approved.

## 0.5.1 hardening summary

| Area | Delivered | Evidence status |
|---|---|---|
| Docker isolation | Bounded startup/port/readiness polling with early-exit detection; no `--rm` so diagnostics survive startup failure; always force-remove containers in `finally` on success, errors and interruption; random per-session password passed via process environment, never argv; redacted diagnostics/logs; image pull hint; `keep: true` retains only ready containers; cleanup failures reported without masking the original error. | Unit lifecycle/failure/redaction tests (`test_isolation_lifecycle.py`); live integration tests (`test_docker_isolation.py`) validated on hosted Ubuntu CI because the local Docker daemon was unavailable (WSL update required). |
| Docker target isolation | In `docker` mode migrations, seed, benchmarks and scratch databases run only inside the container; the configured target DSN is not contacted. | Unit + live Docker integration test with an unreachable target DSN. |
| HypoPG detection/API | Availability vs installed state, version/function diagnostics, isolated-only `CREATE EXTENSION hypopg`, strict single-statement `CREATE INDEX` parser/validator, bound-parameter `hypopg_create_index`, supported-method checks (btree/brin/hash/bloom; GIN/GiST/SP-GiST rejected safely), matched fresh before/after `EXPLAIN`, list/reset helpers, reset rollback/close on failure, credential redaction. | Unit tests (`test_hypopg_adapter.py`, `test_index_ddl.py`); live PostgreSQL 16.11 + HypoPG 1.4.6 integration (`test_hypopg_postgres.py`, 5 tests passed locally with `TRACEIMPACT_REQUIRE_HYPOPG=1`). |
| Index advisor | Composite, partial and expression candidates where supported; per-candidate HypoPG pair verification with explicit fallback/notes; repeated/multiple candidates reset hypotheticals; never reports hypothetical indexes as physical and never creates permanent indexes on user databases. | Extended unit tests (`test_index_advisor.py`); live HypoPG integration including CLI `index recommend` in scratch isolation. |
| CI | PostgreSQL 13-16 service-container integration matrix plus dedicated `docker-isolation` and `postgres-hypopg` jobs with SHA-pinned actions, least-privilege permissions, and required-mode env switches that fail instead of skipping. | Hosted CI passed all 8/8 jobs on `6eecc2f` (run [52800122671](https://github.com/lathikasakthivel/traceimpact/actions/runs/52800122671)) and all 11/11 jobs on validation commit `654fafb` (run [52903553523](https://github.com/lathikasakthivel/traceimpact/actions/runs/52903553523)); exact per-job results in the [0.5.1 validation report](release/0.5.1-validation-report.md). |
| Compatibility | PostgreSQL 16.11 + HypoPG 1.4.6 live locally; PostgreSQL 13.22/14.25/15.20 core integration exercised locally without HypoPG installed; hosted CI runs PostgreSQL 13-16 matrix plus PostgreSQL 16 + distro `postgresql-16-hypopg` (16.16 + HypoPG 1.4.0 on runs `52800122671` and `52903553523`). | Exact counts and skip classifications in [0.5.1 validation report](release/0.5.1-validation-report.md). PG13-15 with HypoPG installed not exercised. |

0.5.0 adds Stage 5 "application performance intelligence" on top of 0.4.0:
opt-in Python runtime capture, observed query-to-endpoint attribution,
evidence-graded N+1 detection/quantification, request/DB correlation,
before/after capture comparison, additive SQLite runtime storage and
`runtime analyze` / `runtime compare` commands. All 0.4.0 and earlier features
remain and existing configs/stores/CLI commands are unchanged.

## Stage 5 (0.5.0) summary

| Area | Delivered | Evidence status |
|---|---|---|
| Runtime observation | `RuntimeRecorder` with `contextvars` request scopes, bounds (`max_events`, `max_requests`), request-level sampling, opt-in source capture and failure isolation; normalised SQL only, no parameter values/error messages/query strings/credentials; per-capture random HMAC-SHA256 binding tokens (never exported) | Unit-tested (`test_runtime_recorder.py`); live PostgreSQL 16.11 integration via DB-API and SQLAlchemy instrumentation (`test_stage5_postgres.py`). Client-side timings, not server plans |
| Integrations | SQLAlchemy engine cursor events (`instrument_sqlalchemy` → unsubscribe), PEP 249 connection/cursor proxy (`instrument_connection`), Django `connection.execute_wrapper` helper (`django_execute_wrapper`/`django_instrumentation`), WSGI `RuntimeMiddleware` and ASGI `ASGIRuntimeMiddleware`, explicit `recorder.request(...)` scope; lazy optional imports, no new dependencies | Unit-tested with fakes (`test_runtime_integrations.py`); live psycopg2 + SQLAlchemy 2.0.38 integration and optional live Django 6.0.11 run locally. Native EF Core/Npgsql runtime hooks deferred |
| Runtime analysis | Query-shape grouping by `shape_key` (IN-list cardinality collapsed), classification `batched` / `below_threshold` / `repeated_constant` / `inconclusive_repeat` / `n_plus_one` with high/medium/low confidence; `nplusone_findings` only `n_plus_one`; redundant executions/time quantification; observed endpoint/query map and request/DB correlation with caveats; sampling/truncation notes | Unit-tested (`test_runtime_analyzer.py`) and live integration; heuristic thresholds configurable (`runtime.min_repetitions`, `min_distinct_bindings`), no per-pattern allow-list yet |
| Capture comparison | Endpoint-by-endpoint verdicts (`improved`, `regressed`, `mixed`, `unchanged`, `inconclusive`, `not_comparable`); structural signals from observed counts; timing signals only with sufficient requests on both sides; environment/sampling/truncation/small-sample warnings and evidence strings | Unit-tested (`test_runtime_compare.py`); live SQLAlchemy before/after comparison locally. Timings are observed client-side values |
| Storage and CLI | Additive `runtime_captures` table (`CREATE TABLE IF NOT EXISTS`, unchanged `stats()` shape) with save/get/list/delete/analysis methods and `runtime_stats()`; `traceimpact runtime analyze` / `compare` with `stored:LABEL` resolution, JSON/terminal output, file output and `--fail-on-regression` exit `10`; `runtime` config section with defaults | Unit-tested (`test_runtime_storage.py`, `test_runtime_capture.py`, `test_runtime_cli.py`); existing 0.4.0 configs/databases/CLI tests remain passing |
| Demo | `demo/ecommerce/scripts/runtime_demo.py` captures the SQLAlchemy N+1 loop (`customer_orders_n_plus_one`) vs batched fix (`customer_orders_batched`) on the seeded demo DB, analyzes and compares them | Executed locally on PostgreSQL 16.11 (5 requests/capture): 41.00 → 3.00 queries/request, 2 → 0 N+1 findings, 10 → 0 occurrences, 190 → 0 redundant executions, 227.300 → 0.000 ms redundant DB time, verdict `improved`, structural check PASS. Timings illustrative local values |
| Research and docs | `docs/research/stage-5-competitive-analysis.md`, `docs/research/stage-5-technical-feasibility.md`, `docs/stage-5-implementation-report.md`, `docs/security.md`, `docs/adr/0006-runtime-capture-and-analysis.md`; updated README, architecture, CLI, configuration, ORM support, development, demo runbook | Public documentation review only; no head-to-head benchmark or "first/only" claim |
| Security tests | Supplied secret/parameter values and exception messages absent from capture/analysis JSON; literal redaction covers standard/prefixed/dollar-quoted literals, comments, casts and placeholders; binding tokens differ for varying values and are not reversible without the secret; recorder failures never propagate | Unit-tested (`test_runtime_recorder.py`, `test_runtime_analyzer.py`, `test_sql_parser.py` updates) and checked in live integration tests |

Stage 5 known limitations: N+1 classification is heuristic and may flag
legitimate per-item loops/retries unless thresholds are tuned; runtime capture
is Python-only and opt-in; observations are client-observed timings
(correlation, not causation; concurrent queries can overlap); captures are
metadata artifacts (route names, optional source paths) with no automatic
retention/pruning; static endpoint inference, production-traffic replay with
captured parameters, auto-fix SQL generation, OpenTelemetry import/export, EF
Core/Npgsql runtime hooks and distributed traces are deferred. Docker, HypoPG,
live GitHub/GitLab publishing, GitHub-hosted CI and PyPI trusted publishing
remain unverified locally and are tracked in the
[0.5.0 public release checklist](release/0.5.0-public-release-checklist.md);
local acceptance results are in the
[0.5.0 acceptance report](release/0.5.0-acceptance-report.md).

## Stage 4 (0.4.0) summary

| Area | Delivered | Evidence status |
|---|---|---|
| ORM validation | Conservative SQLAlchemy/Django/EF Core extraction extended for common patterns (boolean expressions, `in_`, `select_from`, scalar aggregate wrappers, lookups, projections, joins); untranslatable constructs refused; realistic fixtures under `tests/fixtures/orm/`; `docs/orm-support.md` records supported/refused patterns and limitations | Unit-tested; SQLAlchemy 2.0.38 runtime compile comparison and optional Django 6.0.11 comparison run locally; EF Core 10.0.8 probe observed manually (not a CI dependency). Not full framework support |
| PostgreSQL schema modeling | Catalog/parser/introspection extended for complex `CREATE/ALTER`, composite/partial/expression/covering indexes, FKs/constraints, generated columns, partitioned tables, views/materialized views, sequences/dependencies; identifier rewrites on renames (predicates/expressions/includes/constraints/generated expressions, skipping literals); catalog `notes` for unsupported/dynamic SQL; confirmed vs. inferred dependency columns + parse status; drift normalization and notes; realistic migration history fixtures under `tests/fixtures/migrations/history/` | Unit-tested (`test_schema_modeling.py`, `test_sql_dependencies.py`, `test_impact.py`, `test_schema_drift.py`); live PostgreSQL 16.11 integration in `test_stage4_postgres.py`. Procedural/dynamic SQL annotated, not expanded; migrations never auto-executed against external targets |
| Benchmark reproducibility | Named profiles (`quick` 5/1, `standard` 20/3, `thorough` 50/10; CLI > profile > config), `cache_mode` `warm`/`cold` (`DISCARD ALL`, session-cold only), environment metadata per run, noise/CV, sample sufficiency, bootstrap CI, plan-vs-timing separation, environment comparability checks | Unit-tested (`test_reproducibility.py`); local PostgreSQL 16.11 integration for metadata and cache-mode comparability. Shared-buffer/OS-cache coldness not claimed |
| Onboarding | PostgreSQL URL validation/normalization + password masking, connection failure hints, platform-aware `init` next steps (PowerShell vs POSIX), expanded `doctor` diagnostics; install quick-start path | Unit-tested (`test_onboarding.py`); `doctor`/`init` exercised locally on Windows. First PyPI publish still pending |
| E-commerce demo | `demo/ecommerce/` with six related tables, FKs/checks, base/regression/fix migrations, deterministic `seed.py`, `queries.sql` (7 queries / 12 measured variants), raw SQL + SQLAlchemy ORM repository with deliberate inefficiencies and N+1 example, healthy/regression configs, optional `setup_demo_db.py`, runbook | Unit-tested static consistency (`test_demo_ecommerce.py`); executed locally in scratch isolation against PostgreSQL 16.11. The deliberate N+1 loop was illustrative in Stage 4; Stage 5 adds runtime capture/quantification (`runtime_demo.py`) |
| Contributor experience | `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, issue/PR templates, ADRs under `docs/adr/`, architecture/development docs, contributor roadmap and good-first-issues, competitive analysis update | Documentation review complete |
| Competitive analysis | Evidence-based comparison in `docs/research/stage-4-competitive-analysis.md` covering pgMustard, pganalyze, PoWA, RegreSQL, QueryDrift, HypoPG and migration/benchmark tooling | Public documentation review only; no head-to-head benchmark or "first/only" claim |

Stage 4 known limitations extend the existing sections below: ORM
reconstruction is representative and limited to Python/C#; procedural/dynamic
SQL is annotated rather than expanded; cold cache is session-only; Stage 4 did
not automatically detect N+1 loops (Stage 5 adds opt-in runtime detection for
Python applications); Docker, HypoPG, live GitHub/GitLab publishing,
GitHub-hosted CI and PyPI trusted publishing remain unverified locally and
are tracked in the
[0.5.0 public release checklist](release/0.5.0-public-release-checklist.md);
local acceptance results are in the
[0.5.0 acceptance report](release/0.5.0-acceptance-report.md).

Sections 1–4 below retain the Stage 3 (0.3.0) inventory and deferred checklist
for historical detail; Stage 5 and Stage 4 summaries above take precedence
where they extend those lists. Final local acceptance (2026-12-29) exercised
Python 3.10–3.13 and PostgreSQL 13–16; see the
[0.5.0 acceptance report](release/0.5.0-acceptance-report.md) for evidence
superseding historical "not exercised locally" gap entries.

---

## 1. Implemented feature inventory

Status legend: **Done** — implemented and covered by unit tests (and
integration tests where marked); **Done (library only)** — implemented and
tested as a library API but not wired into a CLI command; **Partial** — works
with documented limitations.

### Core

| Feature | Status | Notes |
|---|---|---|
| `traceimpact.yml` configuration with defaults, env expansion `${VAR}` / `${VAR:-default}`, `.env` loading, strict unknown-key rejection | Done | `config.py`, pydantic v2, `extra="forbid"` on every section. `.env` never overrides existing environment variables. |
| Stable error hierarchy and exit codes (`0,1,2,3,4,5,6,7,8,10,130`) | Done | `errors.py`, mapped in `cli/main.py`. |
| Config discovery (cwd + parents; `--config` override) | Done | |
| Git metadata (commit, branch) attached to runs/baselines when inside a repo | Done | Graceful when not a git repo. |
| Git ref helpers: ref existence, merge-base, file lists/contents at a ref, diff text, porcelain status parsing | Done | `git_utils.py`; used by impact analysis and changed-query selection. |
| Optional local REST API (`traceimpact serve`) | Done | Requires the `api` extra (FastAPI/uvicorn); loopback `127.0.0.1` default; optional/required bearer token (`TRACEIMPACT_API_TOKEN`), remote opt-in (`--allow-remote`), CORS off unless explicit origins, docs off by default in remote mode. Includes impact and verification endpoints. |

### SQL processing

| Feature | Status | Notes |
|---|---|---|
| Statement splitting with quotes, `--`/nested `/* */` comments, dollar quotes | Done | |
| Query directives: `-- name:`, `-- description:`, `-- params:`, `-- params-json:`, `-- param-set:`, `-- param:`, `-- tag:` | Done | |
| Named `:param` placeholders → psycopg2 `%(param)s` only in code regions | Done | |
| Normalisation and 16-hex fingerprint shared across literal / `:name` / `%(name)s` / `%s` / `$1` forms | Done | sqlglot with regex fallback. |
| `/* traceimpact:qid=<id> */` tags as stable query identity | Done | Stripped before fingerprinting. |
| SQL anti-pattern analysis (13 patterns: `SELECT *`, leading wildcard, function on column, `NOT IN`, `OR` in `WHERE`, missing `LIMIT`, large `OFFSET`, `ORDER BY random()`, large `IN`, join without condition, subquery in `WHERE`, repeated subquery, `DISTINCT`) | Done | sqlglot AST. |
| Table/column dependency extraction | Done | Used by the index advisor. |
| Schema-change parsing (`CREATE INDEX`, `DROP INDEX`, `CREATE TABLE`, `ALTER TABLE` add/drop/type/constraints, `DROP TABLE`, renames) | Done | Exported from `traceimpact.sql`; used by the impact engine's versioned schema catalog and migration analysis. |
| sqlglot parse-warning suppression | Done | `quiet_sqlglot()` context manager in `sql/parser.py`; avoids noisy warnings on partial/vendor SQL. |

### Discovery and onboarding

| Feature | Status | Notes |
|---|---|---|
| `traceimpact scan` read-only project discovery | Done | Detects frameworks/ORMs, SQL query files, embedded SQL, migration directories, seed scripts and PostgreSQL URL candidates; optional read-only DB probe (`--check-db`). Never executes project code. |
| Framework/ORM detection | Done (advisory) | Django, Flask, FastAPI, SQLAlchemy, Alembic, Prisma, TypeORM, Sequelize, Knex, Drizzle, node-postgres, Rails, Go SQL. |
| Embedded SQL extraction/export | Done | Python AST extraction reused from code attribution; exports to `queries/discovered.sql`. |
| `traceimpact init` tailored config generation | Done | Writes commented `traceimpact.yml`; references discovered query files, exports embedded SQL when no query files exist, falls back to `queries/example.sql` with `--example`. `--force` without `--database-url` ignores a stale URL from the old config. |
| DSN masking in discovery/scan output | Done | `mask_dsn`; credentials never printed unmasked. |
| Integration test for scan/init/config generation | Done (unit) | `test_discovery.py`, `test_cli_stage2.py`; manually verified on the demo and a temp project. |

### Change impact engine

| Feature | Status | Notes |
|---|---|---|
| Versioned schema catalog from ordered migrations | Done | `impact/catalog.py`: tables, columns, indexes, constraints; `schema_version` content hash; base-ref files read via git. |
| Catalog diffing (dropped/added indexes with table/columns/definition, type changes, constraints, renames) | Done | Recovers the table/columns/definition that a standalone `DROP INDEX` lacks. |
| Dynamic/conditional migration analysis | Done | `impact/dynamic.py` literal-masks procedural bodies, finds the innermost `IF`/`ELSIF`/`ELSEIF`/`WHEN`/`ELSE` guard before each DDL/`EXECUTE`, skips `END IF`, and annotates catalog/changes with notes and conditional/dynamic fields. Heuristic, not an execution engine. |
| Live schema introspection and drift detection | Done | `DatabaseAdapter.introspect_catalog()` reads PostgreSQL tables/columns/constraints/indexes for selected schemas; `traceimpact drift` compares migration expectations with the live schema, masks DSN passwords, supports `--replay` (isolated scratch/docker migrations introspection, never mutating the target), `--schema`, `--migration`, JSON/file output, `--no-fail` and exit `10`. Verified against local PostgreSQL 16.11. |
| Migration planning relative to base ref / explicit files / latest | Done | Handles explicit changed-file sets without falling back to latest; no-changed-migration case keeps a non-empty schema version. |
| Change attribution across migrations, SQL files and Python code | Done | Reuses `parse_schema_changes`, `extract_dependencies`, `map_queries_to_code`, `attribute_changes`, `parse_unified_diff`; produces affected queries with reasons, source references and affected tables/columns/indexes/constraints. |
| Re-benchmarking priority / risk ranking | Done | Risk level, priority and reasons per affected query. |
| Fix candidate generation | Done | `restore_index` (recovered definition), `create_index` (index advisor), `analyze`; deterministic ids tied to the impact id; hypotheses only, never applied automatically. |
| Multi-fix composition | Done | `impact/composition.py` detects compatible/incompatible members (duplicate/conflicting index definitions and names), redundant members, interactions, warnings, expected effects and combined SQL; `impact compose` prints/JSON output and exits `10` when incompatible. |
| Persistent impact records | Done | SQLite tables `impacts`, `fix_candidates`, `verifications`; content-addressed id from schema versions, commit, query fingerprints and changes; re-save preserves candidate verification status. |
| `traceimpact impact analyze|list|show|candidates|compose|delete` | Done | Human and JSON output; `--no-save`, `--no-code`, explicit `--migration`/`--changed-file`/`--base`. |
| REST endpoints for impacts/candidates/verifications | Done | See `docs/architecture.md`. |

### Counterfactual verification

| Feature | Status | Notes |
|---|---|---|
| `traceimpact verify` before/after measurement vs stored baseline | Done | Target from candidate, impact record, `--query` or config; baseline from `--baseline`/`ci.baseline`; applies fix in scratch/docker isolation and compares both states with `compare_query`. |
| Verdicts: `resolved`, `partially_resolved`, `not_resolved`, `worse`, `inconclusive` | Done | Exit `0` for resolved/inconclusive, `10` for partially/not resolved/worse. |
| Multi-fix verification | Done | Repeated `--candidate` composes candidates, refuses incompatible compositions (exit `10`, target untouched), verifies the combined fix and stores composition details. |
| Read/write/storage/lock/throughput trade-offs | Done / Partial | Storage estimate + actual `pg_relation_size` where available; optional empirical write cost via `--write-sql`; optional concurrent load probe via `--concurrency` recording latency and throughput (QPS) before/after and flagging throughput regressions. Static DDL lock/rewrite risk classification plus an empirical isolated lock-contention probe (`--no-lock-probe` to disable). No open-loop arrival model, deadlock analysis or production-like write mixes. |
| Persistence and candidate status updates | Done | Saves verification (including composed candidate ids, lock risks/probe, throughput) and updates candidate status (`verified_resolved`, `verified_partially_resolved`, `verified_not_resolved`, `verified_worse`, `inconclusive`). |
| External-target safety (`--allow-external`) | Done | In `mode: none`, refuses unless explicitly allowed; accepts only reversible `CREATE INDEX`/`ANALYZE`, refuses `CREATE INDEX ... IF NOT EXISTS` when the index already exists, drops created indexes afterwards; external mode does not run migrations/seed. The lock probe only runs in isolated modes. |

### Execution plans and adapters

| Feature | Status | Notes |
|---|---|---|
| `PlanIR` database-agnostic plan model (`PlanNode` tree, buffers, costs, actuals, estimates, filters, keys) | Done | PostgreSQL node type names are used as the initial vocabulary. |
| PostgreSQL JSON plan parser (`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`) | Done | Fixtures cover index scan, seq scan, nested loop, hash join, parallel, sort spill, regressed/improved. |
| `DatabaseAdapter` abstract interface + adapter registry | Done | Only PostgreSQL ships. |
| PostgreSQL adapter: `explain`, `measure` (rollback-only), `execute`/`execute_script` (commit, setup only), `list_tables`, `list_indexes`, `relation_stats`, `introspect_catalog` (tables/columns/constraints/indexes for selected schemas), `has_extension`, `measure_write_cost`, `explain_with_hypothetical` (HypoPG) | Done | `explain_with_hypothetical` live path unverified here (see gaps). `introspect_catalog` verified against live PostgreSQL 16.11 in Stage 3 integration tests. |

### Benchmarking

| Feature | Status | Notes |
|---|---|---|
| Warmup + repeated timed iterations, latency statistics (min/max/mean/median/p95/p99/stdev), IQR outlier trimming for summaries (≥ 8 samples) | Done | Raw samples are preserved. |
| Concurrency (`benchmarks.concurrency`, one connection per worker) | Done | |
| Parameter sweeps with `#1`, `#2` variant ids; `parameter_sweep: false` to measure only the first set | Done | |
| Isolation modes: `scratch` (throw-away DB on the same server), `docker` (ephemeral `postgres:16` container), `none` (external DB) | Done / Partial | `scratch` and `none` verified against a live cluster; `docker` unit-tested only (daemon unavailable in this environment). |
| `--no-isolation` per-command override | Done | |
| Migrations (`migrations_dir`, `migrations_pattern`, `migrations_include`/`migrations_exclude`) and seeding (`seed_script`, `seed_sql`) in isolated runs | Done | |
| Dataset scaling (`dataset_sizes`) with schema reset between sizes and `TRACEIMPACT_DATASET_SIZE` for seed scripts | Done | |
| Safety rule: non-isolated targets are never mutated unless `benchmarks.setup_target: true` | Done | Covered by unit + integration tests. |
| Database context captured per run (relation stats, existing indexes) | Done | Used by index reporting and estimates. |
| One failing query does not abort the run; the error is recorded per query | Done | |

### Analysis and diagnostics

| Feature | Status | Notes |
|---|---|---|
| Plan-rule diagnostics (repeated seq scan in loop, seq scan small/large/full table, row-estimate mismatch, nested-loop many iterations, sort/hash spills, index scan with many filtered rows, high buffer reads) | Done | |
| SQL pattern findings merged into diagnostics | Done | |
| Plan diff (scan/join changes, added/removed nodes, operator deltas, buffer/time deltas, estimate error) | Done | |
| Regression scoring (latency 0.45, buffers 0.25, plan 0.20, estimates 0.10; configurable weights/scale/thresholds) | Done | |
| Statistical evidence: Welch's t-test, Mann-Whitney U, Cohen's d, p-value + minimum effect size, minimum sample threshold | Done | Pure-Python implementations. |
| Classification (`regression`, `improvement`, `unchanged`, `noise`, `new`, `missing`, `error`) and severity (`none`/`info`/`warning`/`critical`) | Done | |
| Layered causality diagnosis (plan-level, operator attribution, statistical, code hints) | Done | |
| Index advisor: composite B-tree (equality → range → `ORDER BY`), single-column B-tree, join keys, trigram GIN, coverage filtering, prefix dedupe, redundancy detection, HypoPG verification, storage estimate, heuristic/empirical write cost | Done / Partial | HypoPG path unverified live here. |
| Isolated index test (`index test`): before/after read measurement, optional `--write-sql` write-cost measurement, `mode: none` guard (`--allow-external`) and index drop afterwards | Done | |
| `index recommend` captures plans and introspects indexes in the configured isolation environment | Done | |

### Storage, baselines, reporting

| Feature | Status | Notes |
|---|---|---|
| SQLite metadata store (baselines, label bindings, runs, comparisons, reports, impacts, fix candidates, verifications) | Done | Zero-config; local file. |
| Content-addressed baseline ids (query id, query fingerprint, plan fingerprint, git commit, environment, schema version, config hash) | Done | Idempotent re-save; distinct variants per parameter set. |
| Labels with move-on-replace semantics; old baselines remain addressable by id | Done | |
| Baseline resolution: `latest`, label, id | Done | |
| Export/import baselines as JSON | Done | |
| Reports: terminal (rich), Markdown, self-contained HTML, JSON | Done | Jinja2 templates. |
| Report kinds: analysis, benchmark, comparison, gate, index, report | Done | |
| `traceimpact gate` writes HTML/JSON/Markdown, publishes nothing externally, exits `10` on policy failure | Done | |
| Failure-policy precedence: `--fail-on` > `ci.fail_on` > `thresholds.gate_fail_on` | Done | Unit-tested. |
| `--update-baseline` on a passing gate | Done | Refuses when any query regressed or errored. |

### Workload intelligence

| Feature | Status | Notes |
|---|---|---|
| `workload profile` from `pg_stat_statements` (filters by DB and `min_calls`, orders by total time, computes shares) | Done | Requires `pg_stat_statements` available/preloaded on the server. |
| `workload replay` with concurrency, fixed iterations or duration, isolated by default, rollback-only execution | Done | |
| Replay filtering of bind-parameter (`$1`), session/transaction control and DDL statements | Done | |

### Code-to-query attribution

| Feature | Status | Notes |
|---|---|---|
| Python AST extraction of raw DB-API `execute()`, SQLAlchemy `text()`, Django `objects.raw()`, generic helper calls with SQL literals, qid tags in SQL or nearby comments; representative PostgreSQL SQL reconstructed for common SQLAlchemy `select()`/`query()` and Django QuerySet chains; conservative refusal when a builder chain is not translatable | Done | Python extractor + builder reconstruction are unit-tested; refusal covers untranslatable projections/filters/joins/order/group/having/limit/offset/distinct/expressions, Django positional args, `Q` objects, unknown lookups, relation traversal and annotations. |
| C# / Entity Framework Core extraction: raw/interpolated SQL (`FromSqlRaw`, `ExecuteSqlRaw`, `SqlQueryRaw`, …) and LINQ chains reconstructed to SQL | Done | `code.languages` supports `csharp` (aliases `c#`, `cs`, `dotnet`, `efcore`); refuses unsupported calls, leftover lambda parameters, interpolated-string predicates, unparseable `OrderBy`/`Select`, non-integer `Take`/`Skip` and non-literal `Find` args. Unit-tested only (no live .NET runtime). |
| `code map` by qid first, then SQL fingerprint | Done | Verified on the demo (6/6 queries mapped). |
| `tag_sql`, `strip_qid`, unified-diff parsing and change-to-query attribution | Done | Used by the impact engine and `traceimpact check`; diff attribution is no longer library-only. |

### CI / PR intelligence

| Feature | Status | Notes |
|---|---|---|
| Provider-neutral CI layer (`traceimpact/ci/`) | Done | `PrContext`, provider resolution, `CiProvider` interface; GitHub and GitLab implemented via a shared stdlib HTTP transport (`ci/http.py`), local/no-op fallback. |
| GitHub Actions/PR context detection | Done | `GITHUB_*` + event payload; `TRACEIMPACT_*` overrides for local simulation; `ci.provider` = `auto|github|gitlab|local|none`. |
| Changed-query selection for PRs | Done | Changed files from merge-base diff + uncommitted/untracked; migration/SQL/code attribution; selection modes `changed`, `none`, `all`; base-ref-missing falls back to `all` with a note. |
| `traceimpact check` PR/local check | Done | Benchmarks only affected queries, filters baselines to them, compares against target baseline, writes HTML/JSON/Markdown reports, exits `10` on policy failure. `--all-queries`/`--no-impact`/`ci.changed_queries_only: false` benchmark all. |
| GitHub Checks API publishing | Done (unit-tested with stubbed transport; not live-tested) | Stdlib `urllib`; creates/updates a Check run named by `ci.check_name`; requires `checks: write`. |
| Idempotent PR summary comment | Done (unit-tested with stubbed transport; not live-tested) | Updates the existing comment marked `<!-- traceimpact:summary -->`; requires `pull-requests: write`; Markdown summary also available locally/`--format json`. |
| Composite action (`action.yml`) and reusable workflow (`.github/workflows/traceimpact-gate.yml`) | Done (not run on GitHub-hosted runners yet) | Default `mode: check`; `mode: gate` kept for full-workload gating; inputs for `publish`, `base-ref`, `all-queries`, `fail-on`, `baseline-file`, etc.; workflow permissions include `checks: write`, `pull-requests: write`; `fetch-depth: 0`. |
| GitLab CI context and publishing | Done (unit-tested with stubbed transport; not live-tested) | `ci/context.py` detects `GITLAB_CI`/`CI_*` context and MR IID/target branch; `ci/gitlab.py` posts a commit status (`ci.check_name`) and creates/updates one merge-request note containing `<!-- traceimpact:summary -->`; token from `TRACEIMPACT_GITLAB_TOKEN` (or `GITLAB_TOKEN`/`GL_TOKEN`). Without a token the provider falls back to local/report-only output. Requires a token with `api` scope (`CI_JOB_TOKEN` is not used). |
| Impact persistence from `check` | Done | Persists impact records when schema changes/affected queries/changed SQL exist; changed-query mode `none` persists the no-op impact for traceability. |

### CLI, CI/CD, demo, docs

| Feature | Status | Notes |
|---|---|---|
| CLI commands: `init`, `scan`, `analyze`, `benchmark`, `compare`, `gate`, `check`, `impact analyze/list/show/candidates/compose/delete`, `drift`, `verify`, `report`, `baseline list/save/show/delete/export/import`, `index recommend/test`, `workload profile/replay`, `code extract/map`, `runtime analyze/compare`, `doctor`, `serve`, `version` | Done | `--config` is a per-command option; `python -m traceimpact` is an equivalent entry point. `runtime compare --fail-on-regression` exits `10`. |
| Demo project (schema, regression + fix migrations, seed, queries, app, two configs, reports) | Done | Verified locally against PostgreSQL 16.11; includes Stage 2 scan/impact/verify/check walkthrough and Stage 3 compose/drift/composed-verify walkthrough in `docs/demo.md`. |
| Documentation set (`README.md`, `docs/*.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `ROADMAP.md`) | Done | Updated for 0.3.0/Stage 3 (drift, composition, locks/throughput, GitLab, ORM/C#, packaging/release). |
| Packaging and release automation | Done (not yet run on GitHub/PyPI) | Dynamic version from `traceimpact.version` (`0.5.1`), PEP 639 license metadata, templates/LICENSE in the wheel, legacy `planguard` import/CLI shim, `traceimpact` and `planguard` entry points, `twine check`-clean sdist/wheel validated locally, clean-venv Python 3.10–3.13 wheel install smoke tests pass; `.github/workflows/release.yml` pins Actions to commit SHAs, asserts tag/version, checks wheel contents/entry points/shim, runs clean-install matrix (Ubuntu/Windows/macOS × Python 3.10/3.13), and publishes via PyPI trusted publishing (`pypi` environment, tag-only) then GitHub release (`github-release` environment). |
| Unit test suite | Done | Updated for Stage 5; runtime recorder/analyzer/compare/capture/storage/integrations/CLI tests added. See `docs/stage-5-implementation-report.md` for exact counts and skipped tests (environment-dependent). |
| Integration test suites (`tests/integration/test_postgres.py`, `test_stage2_postgres.py`, `test_stage3_postgres.py`, `test_stage4_postgres.py`, `test_stage5_postgres.py`) | Done | Stage 5 suite: live PostgreSQL 16.11 DB-API psycopg2 proxy, SQLAlchemy 2.0.38 before/after N+1 comparison, and optional live Django 6.0.11 execute wrapper run locally. Stage 1/2 suites include 1 environment-dependent skip (HypoPG unavailable); exact run counts in `docs/stage-5-implementation-report.md`. |

---

## 2. Deferred / not implemented

These are intentional boundaries carried forward from earlier stages (updated
for Stage 4/5 where noted), not hidden gaps. The architecture leaves room for
each.

| Area | Deferred item | Rationale / current state |
|---|---|---|
| Database adapters | MySQL and other engines | PostgreSQL-first; only `postgres` is registered. `PlanIR` is database-agnostic in concept, but node types and plan parsing are PostgreSQL-specific today. |
| Metadata store | Shared/team PostgreSQL store, remote baseline server | SQLite only; team sharing is handled by baseline export/import files. |
| Code attribution | Embedded SQL extraction for JS/TS, Go, Java, Ruby, … | 0.3.0 adds C#/EF Core and ORM reconstruction for common SQLAlchemy/Django/EF patterns; Python and C# are the extraction languages. The mapper and fingerprint matching are language-agnostic. |
| Code attribution | Full ORM fidelity (all SQLAlchemy Core/ORM expressions, all Django lookups/relations/Q/annotations, arbitrary EF LINQ, raw SQL string templates) | Reconstruction is deliberately conservative: unsupported/ambiguous builder chains are refused (no SQL) or left as markers so fingerprints never match misleading SQL. |
| Change impact | AST-based DDL modeling for expressions/partial indexes and complex renames | Catalog parsing and dynamic/conditional analysis are statement/heuristic based; unsupported procedural SQL is recorded as raw changes with guard annotations, not executed. |
| Change impact | Automatic migration patch suggestions | TraceImpact generates candidate SQL but never edits or applies migrations. |
| Verification | Applying fixes to migrations automatically | `verify` evaluates composed candidate SQL in isolation; TraceImpact never edits migrations. |
| Verification | Production-like write-mix modelling, open-loop arrival rates, deadlock analysis | The concurrency probe records latency and throughput at fixed workers; a single optional `--write-sql` statement measures write cost in a rolled-back transaction. The lock probe tests DDL against a concurrent writer/reader with a bounded timeout. |
| CI providers | Azure DevOps, Bitbucket, Jenkins providers | GitHub and GitLab publishing are implemented through the provider interface; others can run `check --no-publish` and use report artifacts. |
| CI reporting | Hosted dashboard, PR inline annotations, trend history | Static reports + GitHub Check run/PR summary comment + GitLab commit status/MR note; no hosted service. |
| Workload intelligence | Replaying parameterised (`$1`) statements by sampling bind values from `pg_stat_statements` | Filtered out of replay today; query text has placeholders anyway. |
| Workload intelligence | Faithful write-workload replay | Every statement runs in a rolled-back transaction; DML is filtered/rolled back, so write amplification is not modelled. |
| Index advisor | Partial indexes, expression indexes, covering `INCLUDE` columns, index-only-scan visibility, bloat/fillfactor, cost-model calibration | Heuristic candidates are composite/single B-tree and trigram GIN; HypoPG verifies read cost only when installed. |
| Index advisor | Automatic index application to migrations | Recommendations and tests only; TraceImpact never edits migrations. |
| Regression analysis | Trend/history analysis across many runs, automatic `git bisect` over commits, commit-level bisecting | Single baseline-vs-current comparison per run; impact records retain history by content-addressed id. |
| Reporting | Charts/time-series in HTML, hosted dashboard | Static self-contained HTML/Markdown/JSON; GitHub Check/comment in `check` mode. |
| API | Authentication, TLS, write/mutation endpoints beyond impact analysis, pagination beyond `limit` | Local-only FastAPI app; binds `127.0.0.1` by default. |
| Packaging | First PyPI publish, signed wheels, Docker image, standalone binaries | Release workflow (`release.yml`, trusted publishing) and clean-install smoke matrix are implemented and locally validated but have not yet run from a `v*` tag. Install from source checkout or git URL until the first release is published. |
| Baseline management | Garbage collection / retention policy | `baseline delete` by id or label only; impact delete removes its candidates/verifications. |
| Notifications | Slack/webhook/email alerts | Out of scope for a local-first tool; use CI artifacts/summaries. |
| Runtime intelligence | Production proxy/packet capture, captured-parameter workload replay, automatic SQL/ORM patch generation, static endpoint/call-graph inference | Runtime capture is opt-in in-process Python instrumentation; captured parameters are never stored (only opaque binding tokens), so replay with captured bindings is not possible; endpoints are observed only; users fix code themselves. |
| Runtime intelligence | EF Core/Npgsql runtime hooks, OpenTelemetry trace import/export, distributed/multi-service traces, shared runtime store | 0.5.0 covers single-process Python observation and local JSON/SQLite storage; the capture JSON contract leaves room for future import/export. |
| Runtime intelligence | Per-pattern N+1 allow-list, automatic retention/pruning, production overhead benchmark | Thresholds (`min_repetitions`, `min_distinct_bindings`) are configurable; classification remains heuristic; captures are bounded but manually pruned; overhead is not claimed or measured under production load. |
| Regression analysis | Runtime-capture trends across many commits, automatic bisection | `runtime compare` compares two captures; historical trend views and commit bisection remain future work. |

---

## 3. Known limitations and technical debt

Ordered roughly by impact on users and on the testing phase.

### Verification gaps in this environment (must be closed in the testing phase)

> **0.5.1 update:** the Docker isolation and HypoPG gaps below (items 1?2) are
> addressed by the `0.5.1` hardening and validation; see
> [0.5.1 validation report](release/0.5.1-validation-report.md) for exact
> executed evidence and remaining environment limitations. Items below retain
> the historical 0.5.0 wording; later entries that were already superseded by
> hosted CI on 2026-12-30 are documented in the 0.5.0 external validation
> report.

1. **Docker isolation (`isolation.mode: docker`) has never run against a real
   Docker daemon here.** Unit tests cover provider selection, DSN handling and
   argument construction; the container start/readiness/teardown path needs a
   live Docker run before it can be called verified.
2. **HypoPG verification (`explain_with_hypothetical`, `--hypopg`) has never
   run against a server with `hypopg` installed.** The integration test skips
   when the extension is unavailable. Without HypoPG, recommendations are
   heuristic-only and carry no `estimated_read_improvement_pct`.
3. **GitHub Actions workflows, the composite action and the reusable workflow
   have not executed on GitHub-hosted runners.** They were authored and
   reviewed locally; YAML syntax and shell steps need a real CI run.
4. **GitHub Checks API and PR comment publishing have not been live-tested
   against GitHub.** Unit tests cover context detection, payloads, idempotent
   update logic and failures using a stubbed transport; publishing needs a real
   repository/token and `checks: write` / `pull-requests: write`.
5. **The demo and integration suites have been exercised on Windows with a
   local PostgreSQL 16.11 cluster only.** Linux CI behaviour (PostgreSQL 16
   service container, bash steps) is expected to work but unverified.
   PostgreSQL 13–15 have also not been exercised locally.
6. **Python versions 3.10–3.12 have not been executed locally** (local runs
   used 3.13); the CI matrix and release workflow cover 3.10–3.13.
7. **The GitLab provider has not run against a live GitLab instance.**
   Context detection, commit-status/MR-note payloads, idempotent note updates,
   failure handling and token redaction are covered by stubbed-transport unit
   tests; a real project access token and merge-request pipeline are needed to
   confirm end-to-end behaviour.
8. **The release workflow has not executed on GitHub or against PyPI.** The
   sdist/wheel build, `twine check`, wheel content/entry-point checks and
   clean-venv install smoke tests were run locally; trusted publishing needs a
   configured PyPI trusted publisher and a real `v*` tag (use TestPyPI first).
9. **ORM/C# static extraction is unit-tested only.** Stage 5 adds live Python
   runtime integration tests (SQLAlchemy 2.0.38, psycopg2 DB-API and optional
   Django 6.0.11) for *executed* queries, but static ORM/C# reconstruction
   itself has no live-framework end-to-end test for EF Core; reconstructed SQL
   is representative and fingerprint matching depends on matching the
   benchmark SQL's shape.
10. **Runtime capture is Python-only and heuristic.** SQLAlchemy, PEP 249
    proxies, Django `execute_wrapper`, WSGI/ASGI middleware and explicit scopes
    are supported; EF Core/Npgsql runtime hooks, async DB drivers with unusual
    wrappers, multi-process workers and distributed traces are not. N+1
    classification may label legitimate per-item loops, retries or polling as
    N+1 unless thresholds are tuned; there is no per-pattern allow-list.
11. **Runtime measurements are client-observed.** Query durations include
    driver/network overhead around the execution call and are not server
    `EXPLAIN` plans; concurrent queries in one request can overlap, so summed
    DB time and DB-time share are relative attribution signals (correlation,
    not causation). Request latency is compared only when durations were
    observed on both sides and both captures meet `min_requests`.
12. **Runtime captures are metadata artifacts.** Even with literal/parameter
    redaction, captures contain normalised SQL shapes, observed route names,
    service/environment labels and optional source paths when enabled. They
    are written as local JSON with best-effort owner-only permissions on
    POSIX, saved captures have no automatic retention/pruning, and they must
    not be committed or shared without review. Overhead under production
    traffic has not been benchmarked.

### Safety and correctness caveats

13. **Transaction rollback does not undo everything.** Benchmarks and
   `EXPLAIN ANALYZE` run inside a transaction that is rolled back, which
   protects tables from DML. It does **not** roll back sequence increments
   (`nextval`), `pg_notify`, advisory locks, large objects written outside the
   snapshot, or functions with external side effects (e.g. `dblink`, `COPY TO
   PROGRAM`, extensions that write files). Only benchmark read-only queries or
   side-effect-free functions against isolated databases.
14. **`isolation.mode: none` with `benchmarks.setup_target: true` mutates the
   target database** (migrations + seed). This is explicit opt-in and
   documented, but there is no confirmation prompt.
15. **`index test` and `verify --allow-external` in `mode: none` create a real
   index on the target database** and drop it afterwards. If the process is
   killed between creation and drop, the index can remain. Prefer
   `scratch`/`docker`.
16. **`verify --allow-external` is intentionally narrow.** It refuses to touch a
   non-isolated target without `--allow-external`; with it, only reversible
   `CREATE INDEX`/`ANALYZE` statements are accepted, `CREATE INDEX ... IF NOT
   EXISTS` is refused when the index already exists (to avoid dropping a
   pre-existing index), migrations/seed are not run on the external target, and
   created indexes are dropped afterwards. Destructive fixes (drops/type
   changes) are never applied externally.
17. **`--write-sql` is executed as raw SQL without `:name` placeholder
    translation** and is measured in a rolled-back transaction; the same
    non-transactional side-effect caveat as (13) applies. `verify` uses the same
    mechanism for write-cost measurement.
18. **Scratch isolation requires `CREATEDB`** on the role connected to the
    maintenance database, and the maintenance database must be reachable on
    the same server. Managed PostgreSQL services that disallow `CREATE
    DATABASE` need `docker` or `none`.
19. **`--no-isolation` does not imply read-only**: it skips migrations/seed
    unless `setup_target: true`, but benchmarked SQL itself is still executed
    (and rolled back) against the target.
20. **`verify` measures twice** (before and after the fix) in a freshly
    prepared database, plus optional write/concurrency probes and the lock
    probe, so it is slower than a single benchmark. Concurrency probes measure
    latency and throughput at fixed workers (no open-loop arrival model,
    lock-wait breakdown or deadlock analysis).
21. **Static lock/rewrite classification is heuristic and conservative**, not
    a planner. It estimates PostgreSQL lock modes, blocking and table rewrites
    from DDL statement patterns; the empirical isolated lock probe is the real
    contention signal. The probe is best-effort, uses a bounded lock timeout,
    runs only in isolated modes, and does not probe `ANALYZE` (`SHARE UPDATE
    EXCLUSIVE`). It does not model lock queues, long transaction chains or
    replica feedback.
22. **Drift detection compares a modelled subset of the schema.** It covers
    tables, columns, indexes, known constraint kinds and column type changes;
    it ignores live named constraints of unmodelled kinds (PostgreSQL-generated
    names would cause false positives). Live-only objects outside the selected
    schemas, privileges, triggers, functions, views/matviews, inheritance,
    partitioning details, collations and storage parameters are not compared.
    The migration side is still reconstructed by statement parsing, so dynamic
    migrations are annotated as conditional rather than expanded.

### Measurement quality

23. **Sub-millisecond queries are noisy on laptops and shared CI runners.**
    The demo's healthy config gates on `critical` for that reason. Default
    thresholds (`latency_pct: 20`, `p_value: 0.05`, `min_effect: 0.3`,
    `min_iterations_for_stats: 5`) are reasonable starting points, not
    universal defaults; calibrate per workload.
24. **Severity starts from the p95 latency delta** even when statistics are
    unavailable (fewer than `min_iterations_for_stats` samples); confidence is
    capped in that case, but the verdict still counts the finding.
25. **Latency is measured client-side per statement** (`measure()` wall clock
    around execute + fetch); network latency to a remote database is included.
    `EXPLAIN ANALYZE` execution time is recorded separately.
26. **Concurrency is fixed per run** (no open-loop arrival-rate model), and
    each worker opens its own connection without pooling.
27. **Row counts and buffer figures come from a single `EXPLAIN ANALYZE`**
    at the start of each query's measurement, not from every iteration.
28. **`workload profile` requires `pg_stat_statements` to be installed and
    preloaded** (`shared_preload_libraries`); otherwise profiling fails with an
    adapter error. Replay of profiles works without it.
29. **Workload replay drops parameterised statements, session control and
    DDL** and rolls back every statement, so its throughput is not a faithful
    production write load.

### Functional limitations

30. **PlanIR vocabulary is PostgreSQL-shaped** (`Seq Scan`, `Bitmap Heap
    Scan`, `Buffers`, …). A second adapter will need a normalisation mapping
    onto shared concepts, which may adjust diagnostics/plan-diff rules.
31. **SQL anti-patterns and index heuristics are sqlglot-based** and cover
    common cases; unusual SQL (stored procedures, dynamic SQL, exotic casts,
    vendor extensions) may fall back to the regex normaliser or be skipped.
32. **The migration schema catalog is reconstructed from migration SQL** and
    understands the statement patterns handled by `parse_schema_changes`.
    Dynamic/conditional statements are guard-annotated (nearest `IF`/`ELSIF`/
    `ELSE`/`WHEN`/`EXECUTE`), not expanded; complex renames or
    migration-framework-generated SQL may be recorded as raw changes with
    incomplete object details. `traceimpact drift` separately compares a live
    PostgreSQL catalog (or isolated replay) with that catalog, limited to the
    modelled objects listed in caveat 22.
33. **Index coverage checks use column prefixes and method equality**;
    expression indexes, opclasses, collations, partial predicates and
    `INCLUDE` columns are not modelled, so a candidate may be recommended even
    when a suitable expression/partial index exists.
34. **Storage estimates for index candidates are heuristics** unless live
    relation stats are available; write overhead is qualitative without
    `--write-sql`. `verify` reports the same estimate/actual behaviour.
35. **Baselines match by `query_id` first, then by SQL fingerprint.** A
    renamed query still matches by fingerprint when the SQL is unchanged, but
    if both a renamed query and another query reuse the old id, the id match
    wins. Baselines are never garbage-collected automatically; use `baseline
    delete` or remove the metadata file to prune.
36. **SQLite store is single-writer**; concurrent CI jobs sharing one metadata
    file on a network share are not supported.
37. **`traceimpact gate` always writes all three report formats** unless
    disabled with `--no-html/--no-json/--no-markdown`; there is no per-format
    config switch. With multiple dataset sizes, only the worst pair determines
    the exit code, and files get `.ds<size>` suffixes.
38. **Changed-query selection is file-based.** It selects queries when changed
    files are migrations, configured SQL query files, or Python/C# code
    attributed to queries (or when changed SQL text matches a query). New
    queries in other languages/frameworks are not extracted automatically, and
    if the base ref is missing locally `check` falls back to benchmarking all
    queries and notes why.
39. **Discovery is static and advisory.** Framework detection uses manifests
    and file layout; embedded SQL extraction is Python and C#; no application
    code is executed. `init` does not generate migrations or seed scripts.
40. **The optional REST API has limited pagination** (`limit` only) and is
    intended for localhost/trusted-network use. It binds to `127.0.0.1` by
    default; non-loopback binding requires `--allow-remote` plus a 16+
    character `TRACEIMPACT_API_TOKEN` bearer token, CORS is off unless explicit
    origins are allowed, and docs are disabled by default in remote mode (see
    [security.md](security.md#api-access-controls)).
41. **First PyPI release is pending**: the release workflow and packaging are
    implemented and build/install smoke-tested locally, but no tag has been
    published; docs still show git/checkout installs as the fallback.
42. **ORM and C# SQL reconstruction is heuristic and static.** Only common
    SQLAlchemy/Django/EF Core builder patterns are translated; unsupported
    chains are refused (no SQL) by design. Reconstructed SQL is representative
    and may differ from the ORM's exact emitted SQL (aliasing, casts, default
    column selection), so fingerprint matches are not guaranteed.
43. **Windows-specific:** Docker isolation invokes the `docker` CLI and was
    not verified on Windows with a running daemon; scratch isolation was
    verified on Windows.

### Technical debt

- `cli/commands/core.py` is large (init/analyze/benchmark/compare/gate/report/
  doctor/version); splitting gate/report helpers out would improve
  readability once behaviour stabilises.
- `benchmark/orchestrator.py` mixes isolation lifecycle, seeding and run
  assembly; it works and is tested, but is the main candidate for refactoring.
- `adapters/postgres/adapter.py` implements both the generic `DatabaseAdapter`
  and PostgreSQL-only methods; the base interface could be widened or split
  into capability protocols.
- `impact/analyzer.py`, `impact/verify.py` and `cli/commands/impact.py` are the
  largest impact modules; verification runs inside the CLI/library process and
  would benefit from a shared "prepared isolated database" lifecycle helper with
  the orchestrator.
- The schema catalog, dynamic-SQL guard analysis, drift comparison, lock
  classifier and discovery layers use statement/regex heuristics over SQL and
  project files; deeper SQL AST-based DDL modeling is deferred.
- `ci/` is provider-neutral with GitHub and GitLab providers, but both providers'
  HTTP paths are covered only by stubbed-transport unit tests, not a live run.
- `.github/workflows/release.yml` and the clean-install matrix are authored and
  the equivalent build/install steps were run locally, but the workflow itself
  has not executed on GitHub or published to PyPI.
- `[tool.ruff]` and `[tool.mypy]` are configured but not enforced in CI;
  `pyflakes` is the enforced linter.
- Demo reports in `demo/reports/` are generated artifacts and should be
  refreshed before handoff/publishing (the directory is gitignored).
- The approved public repository identity is `lathikasakthivel/traceimpact`
  (`https://github.com/lathikasakthivel/traceimpact`). Current-facing URLs in
  `README.md`, `pyproject.toml`, `.github/ISSUE_TEMPLATE/config.yml`,
  `src/traceimpact/config.py`, workflow examples and release docs use that URL;
  pre-approval placeholder notes in historical reports are retained for audit
  context.

---

## 4. Testing-phase handoff checklist

> **Post-acceptance note (2026-12-29):** the local portions of this checklist
> were executed during final acceptance. Evidence, defect fixes, security
> findings and remaining external/unverified items are recorded in
> [docs/release/0.5.0-acceptance-report.md](release/0.5.0-acceptance-report.md)
> and [docs/release/0.5.0-public-release-checklist.md](release/0.5.0-public-release-checklist.md).
> The boxes below are retained as the original planning template; unchecked
> items include the external Docker/HypoPG/live CI/PyPI steps that remain
> blocked locally, plus historical expectations superseded by the acceptance
> fixes (for example demo `verify` now resolving fully after the noise floor
> and view-normalization fixes).

The final end-to-end acceptance testing phase starts only when the project
owner explicitly requests it. Use this checklist to plan and record that
phase.

### A. Environment and prerequisites

- [ ] Confirm the target Python versions (3.10, 3.11, 3.12, 3.13) and run the
      unit suite + `pyflakes` on each.
- [ ] Prepare a PostgreSQL 16 (and at least one older supported version, e.g.
      13 or 14) server reachable by the test role with `CREATEDB`.
- [ ] Prepare a host with a running Docker daemon and `postgres:16` image for
      the Docker isolation tests.
- [ ] Install `hypopg` (and preload `pg_stat_statements`) on a test server to
      exercise the optional extension paths.
- [ ] Decide the repository URL / owner and replace `<owner>/traceimpact`
      placeholders in docs and workflow examples if publishing.
- [ ] Prepare a test repository + token with `checks: write` and
      `pull-requests: write` to exercise live GitHub Checks/PR comment
      publishing.
- [ ] Prepare at least three sample projects (one raw SQL/Alembic-like, one
      Django/SQLAlchemy ORM-style, one C#/EF Core-style) to validate
      `scan`/`init` discovery, generated configs and ORM/C# SQL extraction.
- [ ] Prepare a GitLab test project with a masked project/group access token
      (`api` scope) and merge-request pipeline to exercise commit status + MR
      note publishing.
- [ ] Configure a PyPI trusted publisher (use TestPyPI first) for the release
      workflow's `pypi` environment and confirm the tag/version flow.

### B. Automated suites

- [ ] `python -m pyflakes src/traceimpact tests` — clean.
- [ ] `python -m pytest -o addopts="" -q -m "not integration"` — all unit
      tests pass on every supported Python version.
- [ ] `TRACEIMPACT_TEST_DATABASE_URL=<maintenance-db> python -m pytest -o addopts="" -q -m integration tests/integration`
      — all integration tests pass, with only environment-dependent skips
      (HypoPG when not installed). This includes
      `tests/integration/test_stage2_postgres.py` (impact → candidate →
      verify, CLI `check` with a simulated regression migration, external
      `--allow-external` safety) and `tests/integration/test_stage3_postgres.py`
      (introspection/drift/CLI exit codes, `--replay` not mutating the target,
      lock probe contention/rollback, composed verification, concurrency
      throughput).
- [ ] Run `python -m build`, inspect `dist/` (`twine check`, templates,
      entry point, `License-Expression`), and clean-venv install smoke tests of
      both wheel and sdist (`traceimpact --version`, `python -m traceimpact
      --version`, `--help`, basic commands) on each supported OS/Python.
- [ ] Exercise `.github/workflows/release.yml` with a pre-release tag and
      TestPyPI trusted publishing, then a real release tag; confirm the
      install-test matrix passes on Ubuntu/Windows/macOS × Python 3.10/3.13.
- [ ] Add/execute a live Docker isolation test for Stage 2 paths
      (`verify` and `check` with `isolation.mode: docker`), not only the
      scratch provider.
- [ ] With Docker running: add/execute a live Docker isolation test (start
      container, readiness wait, benchmark against it, teardown; `keep: true`
      behaviour) — currently only unit-tested.
- [ ] With `hypopg` installed: run `traceimpact index recommend` on the demo
      regression schema and verify `hypothetical_tested`,
      `read_cost_before/after` and `estimated_read_improvement_pct` are
      populated; verify the integration HypoPG test passes instead of skipping.
- [ ] Run `python -m pytest --cov=traceimpact --cov-report=term-missing -m "not integration"`
      and record coverage; identify untested branches worth adding.

### C. Demo acceptance (local, from `demo/`)

- [ ] `traceimpact doctor` reports OK for configuration, database connection,
      metadata store and query files (optional items may be WARN).
- [ ] `traceimpact benchmark --label main` exits `0`, stores baselines, and
      writes `reports/baseline.md` (if `-o` used).
- [ ] `traceimpact gate --baseline main` exits `0` with verdict PASS and writes
      `reports/traceimpact-report.{html,json,md}`.
- [ ] `traceimpact gate --config traceimpact-regression.yml --baseline main` exits
      `10`, verdict FAIL, reports critical regressions with diagnosis, and
      writes `reports/regression-report.{html,json,md}`.
- [ ] `traceimpact index recommend --config traceimpact-regression.yml --no-hypopg`
      returns the five expected recommendations; without the regression config
      it returns zero recommendations and 12 existing indexes.
- [ ] `traceimpact index test --config traceimpact-regression.yml --index 1`
      completes in isolation with before/after latency, storage estimate and
      write-cost note; with `--write-sql` it records empirical write overhead.
- [ ] `traceimpact code map` maps all six demo queries to `app.py`; `code map --json`
      shows `match_type: qid` (or `fingerprint`).
- [ ] `traceimpact report --comparison latest --format markdown -o reports/latest.md`
      renders from stored data.
- [ ] `traceimpact workload profile` / `replay` on a database with
      `pg_stat_statements` preloaded (optional; document result).
- [ ] `traceimpact scan --dir demo` reports `raw-sql`, `queries.sql` (6
      queries), embedded SQL in `app.py`, 3 migrations, seed script; masks
      credentials and executes no project code.
- [ ] `traceimpact impact analyze --config traceimpact-regression.yml --migration migrations/002_regression.sql --no-code`
      reports the dropped `idx_orders_status_created_at` (table/columns
      recovered) and added `idx_orders_status`, affected queries and fix
      candidates; `impact list`/`show`/`candidates`/`delete` behave as
      documented.
- [ ] `traceimpact verify --config traceimpact-regression.yml --candidate <restore_index-id>`
      completes in scratch isolation, records a verdict (expected
      `partially_resolved` for the demo), trade-offs and candidate status;
      `verify --file migrations/003_fix.sql` exits `10` with
      `partially_resolved` and resolves the `order_history` variants.
- [ ] `traceimpact drift --config traceimpact-regression.yml --format json` against
      a database at the healthy schema reports in sync (`0`) when migrations
      match, reports drift (`10`) when the live schema differs (for example an
      index dropped/added out of band), and `--no-fail` exits `0`.
- [ ] `traceimpact drift --config traceimpact-regression.yml --replay --format json`
      applies migrations in an isolated scratch database, reports the replayed
      schema and does not change the target database.
- [ ] `traceimpact impact compose <id-1> <id-2>` reports compatibility, redundant
      members/interactions and combined SQL; an incompatible pair exits `10`.
- [ ] `traceimpact verify --config traceimpact-regression.yml --candidate <restore-id> --candidate <create-id>`
      verifies the composed fix, shows composition, lock risks/probe output and
      throughput when `--concurrency` is used; `--no-lock-probe` disables the
      probe; incompatible candidates exit `10` without touching the target.
- [ ] `traceimpact check --config traceimpact-regression.yml --all-queries --no-publish --format json`
      exits `10`, writes reports, includes selection/impact/summary; on a
      clean checkout `check` selects `all`, on a dirty checkout with no
      relevant changes selects `none` and exits `0`.
- [ ] In a temp project with a migration + embedded Python SQL,
      `traceimpact init --dir <tmp> --check-db` generates `traceimpact.yml`,
      `queries/discovered.sql` and detects the framework; `init --force`
      without `--database-url` does not carry over a stale URL.
- [ ] Re-run the healthy gate last so `demo/reports/traceimpact-report.*` shows
      the healthy state, or clean generated demo artifacts.
- [ ] Spot-check the HTML report in a browser (self-contained, readable) and
      the Markdown report in a GitHub-flavoured preview.

### D. CLI contract checks

- [ ] Every command and subcommand `--help` matches `docs/cli.md`.
- [ ] Exit codes match the documented table for: success (`0`), bad config
      (`2`), unreachable database (`3`), gate failure (`10`).
- [ ] `--db` / `TRACEIMPACT_DATABASE_URL` / `database.url` precedence behaves as
      documented.
- [ ] Config typos (unknown keys) fail with exit code `2` and a clear message.
- [ ] Gate `fail_on` precedence: CLI `--fail-on` overrides `ci.fail_on`, which
      overrides `thresholds.gate_fail_on`.
- [ ] `--no-isolation` on a non-isolated target does not apply migrations/seed
      unless `benchmarks.setup_target: true` (verify by checking target schema
      is unchanged).
- [ ] Ctrl-C exits `130` and leaves no `traceimpact_*` scratch databases behind
      (check `pg_database`; use `isolation.keep: false`).
- [ ] `scan`/`init` never execute application code or modify the target
      database (verify schema/data unchanged); `scan` and `check` JSON do not
      leak credentials or tokens.
- [ ] `verify` exit codes: `0` for `resolved`/`inconclusive`, `10` for
      `partially_resolved`/`not_resolved`/`worse`; errors map to `2/3/6/7/8`.
- [ ] `check` failure precedence matches gate (`--fail-on` > `ci.fail_on` >
      `thresholds.gate_fail_on`); `--all-queries`, `--no-impact`,
      `ci.changed_queries_only: false` benchmark all; missing base ref falls
      back to all with a note.
- [ ] `.env` values load for `${VAR}` expansion but never override existing
      environment variables.
- [ ] `impact analyze` with explicit `--changed-file` and no valid base
      ref/explicit migration does not fall back to the latest migration;
      `impact delete` removes candidates/verifications.
- [ ] `drift` exit codes: `0` in sync / `--no-fail`, `10` drift, `2/3/4/7` for
      config/connection/adapter/isolation; `--replay` in `mode: none` refuses
      (requires scratch/docker) and never mutates the target; JSON/file output
      masks DSN passwords.
- [ ] `code extract --language csharp` reconstructs EF Core raw/interpolated SQL
      and LINQ chains and refuses unsupported constructs; Python ORM
      reconstruction refuses untranslatable SQLAlchemy/Django chains.
- [ ] `python -m traceimpact --version` and `python -m traceimpact --help` match
      the console script.

### E. CI/CD acceptance (on GitHub/GitLab or equivalent)

- [ ] Push the repository to a test remote and confirm `.github/workflows/ci.yml`
      passes all three jobs (unit matrix, integration, demo).
- [ ] Call `.github/workflows/traceimpact-gate.yml` from a sample repository with
      a `baseline-file` export; confirm `mode: check` selects changed queries,
      publishes a Check run (`ci.check_name`) and one idempotent PR comment
      (repeated pushes update in place), writes reports, and exits `10` on
      the regression migration; confirm `mode: gate` still passes on the
      healthy schema and fails with `10` on the regression.
- [ ] Use the composite action (`action.yml`) in a sample workflow with a
      PostgreSQL service container; confirm inputs (`mode`, `config`,
      `baseline`, `baseline-file`, `fail-on`, `database-url`, `report-dir`,
      `publish`, `base-ref`, `all-queries`, `extra-args`) behave as documented.
- [ ] Verify the Check run and PR comment on a fork/read-only-token PR with
      `publish: false` / `--no-publish` do not fail the job.
- [ ] Verify the GitLab CI example from `docs/ci-cd.md` (or adapt and note any
      differences): with a masked project/group access token (`api` scope),
      confirm the commit status appears and one idempotent MR note is created
      then updated in place on later pushes; without a token, confirm local
      mode (reports only, no API calls) still works and `--base` selects
      changed queries.
- [ ] Exercise `release.yml` transfer to TestPyPI/PyPI with a real tag; verify
      the version/tag assertion, artifact checks, clean-install matrix, PyPI
      publish and GitHub release job behave as documented.
- [ ] Confirm no secrets/DSNs/tokens leak into logs, JSON summaries or reports.

### F. Safety and edge cases

- [ ] `isolation.mode: none` + `index test` without `--allow-external` refuses
      to touch the target.
- [ ] Failed query in a benchmark run is reported as an error without aborting
      the other queries, and the gate fails according to policy.
- [ ] Seed script failure exits `6` with stderr captured.
- [ ] `baseline export` → delete store → `baseline import --replace-label`
      round-trip preserves labels and baseline ids.
- [ ] Multiple `dataset_sizes` produce `.ds<size>` reports and one baseline set
      per size.
- [ ] Empty query set / missing query files produce a clear error, not a crash.
- [ ] `verify` in `mode: none` without `--allow-external` refuses to touch the
      target; with `--allow-external` it accepts only reversible
      `CREATE INDEX`/`ANALYZE`, refuses `CREATE INDEX ... IF NOT EXISTS` when
      the index already exists, refuses destructive SQL, and drops indexes it
      created.
- [ ] `verify --allow-external` does not apply migrations/seed to the target.
- [ ] `drift --replay` never mutates the target (schema/data unchanged);
      `drift` without `--replay` performs read-only catalog queries only.
- [ ] The empirical lock probe runs only in isolated modes, leaves no created
      index or row changes after rollback, and is skipped by `--no-lock-probe`.
- [ ] Incompatible composed candidates are refused before any database is
      touched.
- [ ] `init --force` without `--database-url` ignores a stale `database.url`
      from the previous config; with `--database-url` it writes the new URL.

### G. Documentation review

- [ ] Re-read `README.md`, `docs/cli.md`, `docs/configuration.md`,
      `docs/ci-cd.md`, `docs/demo.md`, `docs/architecture.md`,
      `docs/development.md`, `docs/security.md` and
      `demo/ecommerce/README.md` against actual behaviour; fix any drift
      (0.4.0/Stage 4 and 0.5.0/Stage 5 commands, config, runtime capture,
      CI providers and packaging are documented).
- [ ] Confirm `docs/project-status.md` reflects the final tested state and
      remaining limitations.
- [ ] Update `CHANGELOG.md` with the tested release/commit.
- [ ] Decide the version/status change (e.g. `0.3.0` → beta) and only then
      declare production readiness.

### H. Sign-off

- [ ] Record environment details (OS, Python, PostgreSQL, Docker, HypoPG,
      pg_stat_statements), commands run, results and any accepted limitations.
- [ ] Review remaining technical debt in section 3 and either fix or
      explicitly accept each item.
- [ ] Obtain explicit approval to declare the release production-ready.
