# Project status

**Version:** `0.2.0` (alpha)
**State:** implementation and internal validation complete; **final
end-to-end acceptance testing and production-readiness sign-off are pending**.

This document is the honest inventory of what is implemented, what is
deliberately deferred, what is known to be weak or unverified, and the
checklist for the final testing phase. Nothing in this repository should be
read as a production-readiness claim until the handoff checklist at the end
has been executed and signed off.

0.2.0 adds Stage 2: zero-friction discovery/onboarding (`scan`, rewritten
`init`), a persistent version-aware change-impact engine (`impact`), a
counterfactual fix-verification command (`verify`), and PR-aware CI reporting
(`check` with GitHub Checks API + idempotent PR comment). The earlier 0.1.0
core (plans, isolated benchmarks, statistical regression scoring, baselines,
index advisor/testing, workload profiling, code extraction/mapping, reports,
API) is unchanged.

---

## 1. Implemented feature inventory

Status legend: **Done** — implemented and covered by unit tests (and
integration tests where marked); **Done (library only)** — implemented and
tested as a library API but not wired into a CLI command; **Partial** — works
with documented limitations.

### Core

| Feature | Status | Notes |
|---|---|---|
| `planguard.yml` configuration with defaults, env expansion `${VAR}` / `${VAR:-default}`, `.env` loading, strict unknown-key rejection | Done | `config.py`, pydantic v2, `extra="forbid"` on every section. `.env` never overrides existing environment variables. |
| Stable error hierarchy and exit codes (`0,1,2,3,4,5,6,7,8,10,130`) | Done | `errors.py`, mapped in `cli/main.py`. |
| Config discovery (cwd + parents; `--config` override) | Done | |
| Git metadata (commit, branch) attached to runs/baselines when inside a repo | Done | Graceful when not a git repo. |
| Git ref helpers: ref existence, merge-base, file lists/contents at a ref, diff text, porcelain status parsing | Done | `git_utils.py`; used by impact analysis and changed-query selection. |
| Optional local REST API (`planguard serve`) | Done | Requires the `api` extra (FastAPI/uvicorn); no auth; localhost by default. Now includes impact and verification endpoints. |

### SQL processing

| Feature | Status | Notes |
|---|---|---|
| Statement splitting with quotes, `--`/nested `/* */` comments, dollar quotes | Done | |
| Query directives: `-- name:`, `-- description:`, `-- params:`, `-- params-json:`, `-- param-set:`, `-- param:`, `-- tag:` | Done | |
| Named `:param` placeholders → psycopg2 `%(param)s` only in code regions | Done | |
| Normalisation and 16-hex fingerprint shared across literal / `:name` / `%(name)s` / `%s` / `$1` forms | Done | sqlglot with regex fallback. |
| `/* planguard:qid=<id> */` tags as stable query identity | Done | Stripped before fingerprinting. |
| SQL anti-pattern analysis (13 patterns: `SELECT *`, leading wildcard, function on column, `NOT IN`, `OR` in `WHERE`, missing `LIMIT`, large `OFFSET`, `ORDER BY random()`, large `IN`, join without condition, subquery in `WHERE`, repeated subquery, `DISTINCT`) | Done | sqlglot AST. |
| Table/column dependency extraction | Done | Used by the index advisor. |
| Schema-change parsing (`CREATE INDEX`, `DROP INDEX`, `CREATE TABLE`, `ALTER TABLE` add/drop/type/constraints, `DROP TABLE`, renames) | Done | Exported from `planguard.sql`; used by the impact engine's versioned schema catalog and migration analysis. |
| sqlglot parse-warning suppression | Done | `quiet_sqlglot()` context manager in `sql/parser.py`; avoids noisy warnings on partial/vendor SQL. |

### Discovery and onboarding

| Feature | Status | Notes |
|---|---|---|
| `planguard scan` read-only project discovery | Done | Detects frameworks/ORMs, SQL query files, embedded SQL, migration directories, seed scripts and PostgreSQL URL candidates; optional read-only DB probe (`--check-db`). Never executes project code. |
| Framework/ORM detection | Done (advisory) | Django, Flask, FastAPI, SQLAlchemy, Alembic, Prisma, TypeORM, Sequelize, Knex, Drizzle, node-postgres, Rails, Go SQL. |
| Embedded SQL extraction/export | Done | Python AST extraction reused from code attribution; exports to `queries/discovered.sql`. |
| `planguard init` tailored config generation | Done | Writes commented `planguard.yml`; references discovered query files, exports embedded SQL when no query files exist, falls back to `queries/example.sql` with `--example`. `--force` without `--database-url` ignores a stale URL from the old config. |
| DSN masking in discovery/scan output | Done | `mask_dsn`; credentials never printed unmasked. |
| Integration test for scan/init/config generation | Done (unit) | `test_discovery.py`, `test_cli_stage2.py`; manually verified on the demo and a temp project. |

### Change impact engine

| Feature | Status | Notes |
|---|---|---|
| Versioned schema catalog from ordered migrations | Done | `impact/catalog.py`: tables, columns, indexes, constraints; `schema_version` content hash; base-ref files read via git. |
| Catalog diffing (dropped/added indexes with table/columns/definition, type changes, constraints, renames) | Done | Recovers the table/columns/definition that a standalone `DROP INDEX` lacks. |
| Migration planning relative to base ref / explicit files / latest | Done | Handles explicit changed-file sets without falling back to latest; no-changed-migration case keeps a non-empty schema version. |
| Change attribution across migrations, SQL files and Python code | Done | Reuses `parse_schema_changes`, `extract_dependencies`, `map_queries_to_code`, `attribute_changes`, `parse_unified_diff`; produces affected queries with reasons, source references and affected tables/columns/indexes/constraints. |
| Re-benchmarking priority / risk ranking | Done | Risk level, priority and reasons per affected query. |
| Fix candidate generation | Done | `restore_index` (recovered definition), `create_index` (index advisor), `analyze`; deterministic ids tied to the impact id; hypotheses only, never applied automatically. |
| Persistent impact records | Done | SQLite tables `impacts`, `fix_candidates`, `verifications`; content-addressed id from schema versions, commit, query fingerprints and changes; re-save preserves candidate verification status. |
| `planguard impact analyze|list|show|candidates|delete` | Done | Human and JSON output; `--no-save`, `--no-code`, explicit `--migration`/`--changed-file`/`--base`. |
| REST endpoints for impacts/candidates/verifications | Done | See `docs/architecture.md`. |

### Counterfactual verification

| Feature | Status | Notes |
|---|---|---|
| `planguard verify` before/after measurement vs stored baseline | Done | Target from candidate, impact record, `--query` or config; baseline from `--baseline`/`ci.baseline`; applies fix in scratch/docker isolation and compares both states with `compare_query`. |
| Verdicts: `resolved`, `partially_resolved`, `not_resolved`, `worse`, `inconclusive` | Done | Exit `0` for resolved/inconclusive, `10` for partially/not resolved/worse. |
| Read/write/storage/concurrency trade-offs | Done / Partial | Storage estimate + actual `pg_relation_size` where available; optional empirical write cost via `--write-sql`; optional concurrent load probe via `--concurrency`. Concurrency probe measures latency at fixed workers, not throughput/lock waits. |
| Persistence and candidate status updates | Done | Saves verification and updates candidate status (`verified_resolved`, `verified_partially_resolved`, `verified_not_resolved`, `verified_worse`, `inconclusive`). |
| External-target safety (`--allow-external`) | Done | In `mode: none`, refuses unless explicitly allowed; accepts only reversible `CREATE INDEX`/`ANALYZE`, refuses `CREATE INDEX ... IF NOT EXISTS` when the index already exists, drops created indexes afterwards; external mode does not run migrations/seed. |

### Execution plans and adapters

| Feature | Status | Notes |
|---|---|---|
| `PlanIR` database-agnostic plan model (`PlanNode` tree, buffers, costs, actuals, estimates, filters, keys) | Done | PostgreSQL node type names are used as the initial vocabulary. |
| PostgreSQL JSON plan parser (`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`) | Done | Fixtures cover index scan, seq scan, nested loop, hash join, parallel, sort spill, regressed/improved. |
| `DatabaseAdapter` abstract interface + adapter registry | Done | Only PostgreSQL ships. |
| PostgreSQL adapter: `explain`, `measure` (rollback-only), `execute`/`execute_script` (commit, setup only), `list_tables`, `list_indexes`, `relation_stats`, `has_extension`, `measure_write_cost`, `explain_with_hypothetical` (HypoPG) | Done | `explain_with_hypothetical` live path unverified here (see gaps). |

### Benchmarking

| Feature | Status | Notes |
|---|---|---|
| Warmup + repeated timed iterations, latency statistics (min/max/mean/median/p95/p99/stdev), IQR outlier trimming for summaries (≥ 8 samples) | Done | Raw samples are preserved. |
| Concurrency (`benchmarks.concurrency`, one connection per worker) | Done | |
| Parameter sweeps with `#1`, `#2` variant ids; `parameter_sweep: false` to measure only the first set | Done | |
| Isolation modes: `scratch` (throw-away DB on the same server), `docker` (ephemeral `postgres:16` container), `none` (external DB) | Done / Partial | `scratch` and `none` verified against a live cluster; `docker` unit-tested only (daemon unavailable in this environment). |
| `--no-isolation` per-command override | Done | |
| Migrations (`migrations_dir`, `migrations_pattern`, `migrations_include`/`migrations_exclude`) and seeding (`seed_script`, `seed_sql`) in isolated runs | Done | |
| Dataset scaling (`dataset_sizes`) with schema reset between sizes and `PLANGUARD_DATASET_SIZE` for seed scripts | Done | |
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
| `planguard gate` writes HTML/JSON/Markdown, publishes nothing externally, exits `10` on policy failure | Done | |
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
| Python AST extraction of raw DB-API `execute()`, SQLAlchemy `text()`, Django `objects.raw()`, generic helper calls with SQL literals, ORM builder markers, qid tags in SQL or nearby comments | Done | Python only. |
| `code map` by qid first, then SQL fingerprint | Done | Verified on the demo (6/6 queries mapped). |
| `tag_sql`, `strip_qid`, unified-diff parsing and change-to-query attribution | Done | Used by the impact engine and `planguard check`; diff attribution is no longer library-only. |

### CI / PR intelligence

| Feature | Status | Notes |
|---|---|---|
| Provider-neutral CI layer (`planguard/ci/`) | Done | `PrContext`, provider resolution, `CheckProvider` interface; GitHub implemented, local/no-op fallback. |
| GitHub Actions/PR context detection | Done | `GITHUB_*` + event payload; `PLANGUARD_*` overrides for local simulation; `ci.provider` = `auto|github|local|none`. |
| Changed-query selection for PRs | Done | Changed files from merge-base diff + uncommitted/untracked; migration/SQL/code attribution; selection modes `changed`, `none`, `all`; base-ref-missing falls back to `all` with a note. |
| `planguard check` PR/local check | Done | Benchmarks only affected queries, filters baselines to them, compares against target baseline, writes HTML/JSON/Markdown reports, exits `10` on policy failure. `--all-queries`/`--no-impact`/`ci.changed_queries_only: false` benchmark all. |
| GitHub Checks API publishing | Done (unit-tested with stubbed transport; not live-tested) | Stdlib `urllib`; creates/updates a Check run named by `ci.check_name`; requires `checks: write`. |
| Idempotent PR summary comment | Done (unit-tested with stubbed transport; not live-tested) | Updates the existing comment marked `<!-- planguard:summary -->`; requires `pull-requests: write`; Markdown summary also available locally/`--format json`. |
| Composite action (`action.yml`) and reusable workflow (`.github/workflows/planguard-gate.yml`) | Done (not run on GitHub-hosted runners yet) | Default `mode: check`; `mode: gate` kept for full-workload gating; inputs for `publish`, `base-ref`, `all-queries`, `fail-on`, `baseline-file`, etc.; workflow permissions include `checks: write`, `pull-requests: write`; `fetch-depth: 0`. |
| GitLab CI usage | Done (local provider only) | `check --no-publish` selects changed queries via git, writes reports and prints the summary; no GitLab MR publishing provider yet. |
| Impact persistence from `check` | Done | Persists impact records when schema changes/affected queries/changed SQL exist; changed-query mode `none` persists the no-op impact for traceability. |

### CLI, CI/CD, demo, docs

| Feature | Status | Notes |
|---|---|---|
| CLI commands: `init`, `scan`, `analyze`, `benchmark`, `compare`, `gate`, `check`, `impact analyze/list/show/candidates/delete`, `verify`, `report`, `baseline list/save/show/delete/export/import`, `index recommend/test`, `workload profile/replay`, `code extract/map`, `doctor`, `serve`, `version` | Done | `--config` is a per-command option. |
| Demo project (schema, regression + fix migrations, seed, queries, app, two configs, reports) | Done | Verified locally against PostgreSQL 16.11; includes Stage 2 scan/impact/verify/check walkthrough. |
| Documentation set (`README.md`, `docs/*.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `ROADMAP.md`) | Done | Updated for 0.2.0/Stage 2. |
| Unit test suite | Done | 358 tests passing (unit, no database required) in the latest local run. |
| Integration test suites (`tests/integration/test_postgres.py`, `tests/integration/test_stage2_postgres.py`) | Done | 13 passed + 1 skipped locally (HypoPG unavailable); full suite 371 passed, 1 skipped. |

---

## 2. Deferred / not implemented

These are intentional boundaries of the 0.2.0 scope, not hidden gaps. The
architecture leaves room for each.

| Area | Deferred item | Rationale / current state |
|---|---|---|
| Database adapters | MySQL and other engines | PostgreSQL-first; only `postgres` is registered. `PlanIR` is database-agnostic in concept, but node types and plan parsing are PostgreSQL-specific today. |
| Metadata store | Shared/team PostgreSQL store, remote baseline server | SQLite only; team sharing is handled by baseline export/import files. |
| Code attribution | Non-Python embedded SQL extraction (JS/TS, Go, Java, Ruby, …) | Python extractor only; framework detection covers more ecosystems, but SQL extraction/attribution of application code is Python. The mapper and fingerprint matching are language-agnostic. |
| Code attribution | Full ORM query reconstruction (Django queryset → SQL, SQLAlchemy Core/ORM builders) | ORM builder calls are recorded as `orm_builder` markers without SQL text; they cannot be fingerprint-matched. |
| Change impact | Live-database schema introspection / drift detection | The schema catalog is reconstructed from ordered migration SQL (base ref + working tree), not read from a live database; drift between migrations and a real database is not compared. |
| Change impact | Dynamic/conditional migrations, procedural SQL, complex renames | Catalog parsing is pattern/statement based; unsupported statements fall back to raw changes and may not update table/column/index details. |
| Verification | Multi-fix composition and applying fixes to migrations automatically | `verify` evaluates one candidate/fix SQL at a time; PlanGuard never edits migrations. |
| Verification | Lock contention, throughput and production write-workload modelling | The optional concurrency probe measures query latency with fixed workers; write cost is a single optional `--write-sql` statement in a rolled-back transaction. |
| CI providers | GitLab merge-request widget, Azure DevOps, Bitbucket, Jenkins providers | Provider interface exists; GitHub is the only publishing implementation. GitLab/other CI can run `check --no-publish` and use report artifacts. |
| CI reporting | Hosted dashboard, PR inline annotations, trend history | Static reports + GitHub Check run/PR summary comment; no hosted service. |
| Workload intelligence | Replaying parameterised (`$1`) statements by sampling bind values from `pg_stat_statements` | Filtered out of replay today; query text has placeholders anyway. |
| Workload intelligence | Faithful write-workload replay | Every statement runs in a rolled-back transaction; DML is filtered/rolled back, so write amplification is not modelled. |
| Index advisor | Partial indexes, expression indexes, covering `INCLUDE` columns, index-only-scan visibility, bloat/fillfactor, cost-model calibration | Heuristic candidates are composite/single B-tree and trigram GIN; HypoPG verifies read cost only when installed. |
| Index advisor | Automatic index application to migrations | Recommendations and tests only; PlanGuard never edits migrations. |
| Regression analysis | Trend/history analysis across many runs, automatic `git bisect` over commits, commit-level bisecting | Single baseline-vs-current comparison per run; impact records retain history by content-addressed id. |
| Reporting | Charts/time-series in HTML, hosted dashboard | Static self-contained HTML/Markdown/JSON; GitHub Check/comment in `check` mode. |
| API | Authentication, TLS, write/mutation endpoints beyond impact analysis, pagination beyond `limit` | Local-only FastAPI app; binds `127.0.0.1` by default. |
| Packaging | PyPI release, Docker image, standalone binaries | Install from source checkout or git URL (`pip install "planguard @ git+…"`). |
| Baseline management | Garbage collection / retention policy | `baseline delete` by id or label only; impact delete removes its candidates/verifications. |
| Notifications | Slack/webhook/email alerts | Out of scope for a local-first tool; use CI artifacts/summaries. |

---

## 3. Known limitations and technical debt

Ordered roughly by impact on users and on the testing phase.

### Verification gaps in this environment (must be closed in the testing phase)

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
6. **Python versions 3.10–3.12 have not been executed locally** (local runs
   used 3.13); the CI matrix covers them.
7. **No non-GitHub CI provider has been exercised in a real pipeline.**
   GitLab's example uses the local provider; there is no live GitLab runner
   result recorded here.

### Safety and correctness caveats

6. **Transaction rollback does not undo everything.** Benchmarks and
   `EXPLAIN ANALYZE` run inside a transaction that is rolled back, which
   protects tables from DML. It does **not** roll back sequence increments
   (`nextval`), `pg_notify`, advisory locks, large objects written outside the
   snapshot, or functions with external side effects (e.g. `dblink`, `COPY TO
   PROGRAM`, extensions that write files). Only benchmark read-only queries or
   side-effect-free functions against isolated databases.
7. **`isolation.mode: none` with `benchmarks.setup_target: true` mutates the
   target database** (migrations + seed). This is explicit opt-in and
   documented, but there is no confirmation prompt.
8. **`index test` and `verify --allow-external` in `mode: none` create a real
   index on the target database** and drop it afterwards. If the process is
   killed between creation and drop, the index can remain. Prefer
   `scratch`/`docker`.
9. **`verify --allow-external` is intentionally narrow.** It refuses to touch a
   non-isolated target without `--allow-external`; with it, only reversible
   `CREATE INDEX`/`ANALYZE` statements are accepted, `CREATE INDEX ... IF NOT
   EXISTS` is refused when the index already exists (to avoid dropping a
   pre-existing index), migrations/seed are not run on the external target, and
   created indexes are dropped afterwards. Destructive fixes (drops/type
   changes) are never applied externally.
10. **`--write-sql` is executed as raw SQL without `:name` placeholder
    translation** and is measured in a rolled-back transaction; the same
    non-transactional side-effect caveat as (6) applies. `verify` uses the same
    mechanism for write-cost measurement.
11. **Scratch isolation requires `CREATEDB`** on the role connected to the
    maintenance database, and the maintenance database must be reachable on
    the same server. Managed PostgreSQL services that disallow `CREATE
    DATABASE` need `docker` or `none`.
12. **`--no-isolation` does not imply read-only**: it skips migrations/seed
    unless `setup_target: true`, but benchmarked SQL itself is still executed
    (and rolled back) against the target.
13. **`verify` measures twice** (before and after the fix) in a freshly
    prepared database, plus optional write/concurrency probes, so it is slower
    than a single benchmark. Concurrency probes measure query latency at fixed
    workers (no open-loop throughput model, lock-wait breakdown or deadlock
    analysis).

### Measurement quality

14. **Sub-millisecond queries are noisy on laptops and shared CI runners.**
    The demo's healthy config gates on `critical` for that reason. Default
    thresholds (`latency_pct: 20`, `p_value: 0.05`, `min_effect: 0.3`,
    `min_iterations_for_stats: 5`) are reasonable starting points, not
    universal defaults; calibrate per workload.
15. **Severity starts from the p95 latency delta** even when statistics are
    unavailable (fewer than `min_iterations_for_stats` samples); confidence is
    capped in that case, but the verdict still counts the finding.
16. **Latency is measured client-side per statement** (`measure()` wall clock
    around execute + fetch); network latency to a remote database is included.
    `EXPLAIN ANALYZE` execution time is recorded separately.
17. **Concurrency is fixed per run** (no open-loop arrival-rate model), and
    each worker opens its own connection without pooling.
18. **Row counts and buffer figures come from a single `EXPLAIN ANALYZE`**
    at the start of each query's measurement, not from every iteration.
19. **`workload profile` requires `pg_stat_statements` to be installed and
    preloaded** (`shared_preload_libraries`); otherwise profiling fails with an
    adapter error. Replay of profiles works without it.
20. **Workload replay drops parameterised statements, session control and
    DDL** and rolls back every statement, so its throughput is not a faithful
    production write load.

### Functional limitations

21. **PlanIR vocabulary is PostgreSQL-shaped** (`Seq Scan`, `Bitmap Heap
    Scan`, `Buffers`, …). A second adapter will need a normalisation mapping
    onto shared concepts, which may adjust diagnostics/plan-diff rules.
22. **SQL anti-patterns and index heuristics are sqlglot-based** and cover
    common cases; unusual SQL (stored procedures, dynamic SQL, exotic casts,
    vendor extensions) may fall back to the regex normaliser or be skipped.
23. **The schema catalog is reconstructed from migration SQL**, not
    introspected from a live database. It understands the statement patterns
    handled by `parse_schema_changes`; dynamic/conditional SQL, procedural
    code, complex renames or migration-framework-generated SQL may be recorded
    as raw changes with incomplete object details, and drift between migrations
    and a live database is not detected.
24. **Index coverage checks use column prefixes and method equality**;
    expression indexes, opclasses, collations, partial predicates and
    `INCLUDE` columns are not modelled, so a candidate may be recommended even
    when a suitable expression/partial index exists.
25. **Storage estimates for index candidates are heuristics** unless live
    relation stats are available; write overhead is qualitative without
    `--write-sql`. `verify` reports the same estimate/actual behaviour.
26. **Baselines match by `query_id` first, then by SQL fingerprint.** A
    renamed query still matches by fingerprint when the SQL is unchanged, but
    if both a renamed query and another query reuse the old id, the id match
    wins. Baselines are never garbage-collected automatically; use `baseline
    delete` or remove the metadata file to prune.
27. **SQLite store is single-writer**; concurrent CI jobs sharing one metadata
    file on a network share are not supported.
28. **`planguard gate` always writes all three report formats** unless
    disabled with `--no-html/--no-json/--no-markdown`; there is no per-format
    config switch. With multiple dataset sizes, only the worst pair determines
    the exit code, and files get `.ds<size>` suffixes.
29. **Changed-query selection is file-based.** It selects queries when changed
    files are migrations, configured SQL query files, or Python code attributed
    to queries (or when changed SQL text matches a query). New queries in
    non-Python languages are not extracted automatically, and if the base ref
    is missing locally `check` falls back to benchmarking all queries and notes
    why.
30. **Discovery is static and advisory.** Framework detection uses manifests
    and file layout; embedded SQL extraction is Python-only; no application
    code is executed. `init` does not generate migrations or seed scripts.
31. **The optional REST API has no authentication and limited pagination**
    (`limit` only); it is intended for localhost use.
32. **No PyPI release**: CI docs use git URLs / checkout installs.
33. **Windows-specific:** Docker isolation invokes the `docker` CLI and was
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
- `impact/analyzer.py` and `impact/verify.py` are the largest Stage 2 modules;
  verification currently runs inside the CLI/library process and would benefit
  from a shared "prepared isolated database" lifecycle helper with the
  orchestrator.
- The schema catalog and discovery layers use statement/regex heuristics over
  SQL and project files; deeper SQL AST-based DDL modeling is deferred.
- `ci/` is provider-neutral, but only the GitHub provider is implemented and
  its HTTP paths are covered by stubbed-transport unit tests, not a live run.
- `[tool.ruff]` and `[tool.mypy]` are configured but not enforced in CI;
  `pyflakes` is the enforced linter.
- Demo reports in `demo/reports/` are generated artifacts and should be
  refreshed before handoff/publishing (the directory is gitignored).
- `README.md` and docs reference `<owner>/planguard` placeholders for the
  eventual repository URL.

---

## 4. Testing-phase handoff checklist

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
- [ ] Decide the repository URL / owner and replace `<owner>/planguard`
      placeholders in docs and workflow examples if publishing.
- [ ] Prepare a test repository + token with `checks: write` and
      `pull-requests: write` to exercise live GitHub Checks/PR comment
      publishing.
- [ ] Prepare at least two sample projects (one raw SQL/Alembic-like, one
      Django/ORM-style) to validate `scan`/`init` discovery and generated
      configs.

### B. Automated suites

- [ ] `python -m pyflakes src/planguard tests` — clean.
- [ ] `python -m pytest -o addopts="" -q -m "not integration"` — all unit
      tests pass on every supported Python version.
- [ ] `PLANGUARD_TEST_DATABASE_URL=<maintenance-db> python -m pytest -o addopts="" -q -m integration tests/integration`
      — all integration tests pass, with only environment-dependent skips
      (HypoPG when not installed). This includes
      `tests/integration/test_stage2_postgres.py` (impact → candidate →
      verify, CLI `check` with a simulated regression migration, external
      `--allow-external` safety).
- [ ] Add/execute a live Docker isolation test for Stage 2 paths
      (`verify` and `check` with `isolation.mode: docker`), not only the
      scratch provider.
- [ ] With Docker running: add/execute a live Docker isolation test (start
      container, readiness wait, benchmark against it, teardown; `keep: true`
      behaviour) — currently only unit-tested.
- [ ] With `hypopg` installed: run `planguard index recommend` on the demo
      regression schema and verify `hypothetical_tested`,
      `read_cost_before/after` and `estimated_read_improvement_pct` are
      populated; verify the integration HypoPG test passes instead of skipping.
- [ ] Run `python -m pytest --cov=planguard --cov-report=term-missing -m "not integration"`
      and record coverage; identify untested branches worth adding.

### C. Demo acceptance (local, from `demo/`)

- [ ] `planguard doctor` reports OK for configuration, database connection,
      metadata store and query files (optional items may be WARN).
- [ ] `planguard benchmark --label main` exits `0`, stores baselines, and
      writes `reports/baseline.md` (if `-o` used).
- [ ] `planguard gate --baseline main` exits `0` with verdict PASS and writes
      `reports/planguard-report.{html,json,md}`.
- [ ] `planguard gate --config planguard-regression.yml --baseline main` exits
      `10`, verdict FAIL, reports critical regressions with diagnosis, and
      writes `reports/regression-report.{html,json,md}`.
- [ ] `planguard index recommend --config planguard-regression.yml --no-hypopg`
      returns the five expected recommendations; without the regression config
      it returns zero recommendations and 12 existing indexes.
- [ ] `planguard index test --config planguard-regression.yml --index 1`
      completes in isolation with before/after latency, storage estimate and
      write-cost note; with `--write-sql` it records empirical write overhead.
- [ ] `planguard code map` maps all six demo queries to `app.py`; `code map --json`
      shows `match_type: qid` (or `fingerprint`).
- [ ] `planguard report --comparison latest --format markdown -o reports/latest.md`
      renders from stored data.
- [ ] `planguard workload profile` / `replay` on a database with
      `pg_stat_statements` preloaded (optional; document result).
- [ ] `planguard scan --dir demo` reports `raw-sql`, `queries.sql` (6
      queries), embedded SQL in `app.py`, 3 migrations, seed script; masks
      credentials and executes no project code.
- [ ] `planguard impact analyze --config planguard-regression.yml --migration migrations/002_regression.sql --no-code`
      reports the dropped `idx_orders_status_created_at` (table/columns
      recovered) and added `idx_orders_status`, affected queries and fix
      candidates; `impact list`/`show`/`candidates`/`delete` behave as
      documented.
- [ ] `planguard verify --config planguard-regression.yml --candidate <restore_index-id>`
      completes in scratch isolation, records a verdict (expected
      `partially_resolved` for the demo), trade-offs and candidate status;
      `verify --file migrations/003_fix.sql` exits `10` with
      `partially_resolved` and resolves the `order_history` variants.
- [ ] `planguard check --config planguard-regression.yml --all-queries --no-publish --format json`
      exits `10`, writes reports, includes selection/impact/summary; on a
      clean checkout `check` selects `all`, on a dirty checkout with no
      relevant changes selects `none` and exits `0`.
- [ ] In a temp project with a migration + embedded Python SQL,
      `planguard init --dir <tmp> --check-db` generates `planguard.yml`,
      `queries/discovered.sql` and detects the framework; `init --force`
      without `--database-url` does not carry over a stale URL.
- [ ] Re-run the healthy gate last so `demo/reports/planguard-report.*` shows
      the healthy state, or clean generated demo artifacts.
- [ ] Spot-check the HTML report in a browser (self-contained, readable) and
      the Markdown report in a GitHub-flavoured preview.

### D. CLI contract checks

- [ ] Every command and subcommand `--help` matches `docs/cli.md`.
- [ ] Exit codes match the documented table for: success (`0`), bad config
      (`2`), unreachable database (`3`), gate failure (`10`).
- [ ] `--db` / `PLANGUARD_DATABASE_URL` / `database.url` precedence behaves as
      documented.
- [ ] Config typos (unknown keys) fail with exit code `2` and a clear message.
- [ ] Gate `fail_on` precedence: CLI `--fail-on` overrides `ci.fail_on`, which
      overrides `thresholds.gate_fail_on`.
- [ ] `--no-isolation` on a non-isolated target does not apply migrations/seed
      unless `benchmarks.setup_target: true` (verify by checking target schema
      is unchanged).
- [ ] Ctrl-C exits `130` and leaves no `planguard_*` scratch databases behind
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

### E. CI/CD acceptance (on GitHub/GitLab or equivalent)

- [ ] Push the repository to a test remote and confirm `.github/workflows/ci.yml`
      passes all three jobs (unit matrix, integration, demo).
- [ ] Call `.github/workflows/planguard-gate.yml` from a sample repository with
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
      differences), including `check --no-publish` selecting changed queries
      via `--base` and writing reports.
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
- [ ] `init --force` without `--database-url` ignores a stale `database.url`
      from the previous config; with `--database-url` it writes the new URL.

### G. Documentation review

- [ ] Re-read `README.md`, `docs/cli.md`, `docs/configuration.md`,
      `docs/ci-cd.md`, `docs/demo.md`, `docs/architecture.md`,
      `docs/development.md` against actual behaviour; fix any drift
      (0.2.0/Stage 2 commands and config are documented).
- [ ] Confirm `docs/project-status.md` reflects the final tested state and
      remaining limitations.
- [ ] Update `CHANGELOG.md` with the tested release/commit.
- [ ] Decide the version/status change (e.g. `0.2.0` → beta) and only then
      declare production readiness.

### H. Sign-off

- [ ] Record environment details (OS, Python, PostgreSQL, Docker, HypoPG,
      pg_stat_statements), commands run, results and any accepted limitations.
- [ ] Review remaining technical debt in section 3 and either fix or
      explicitly accept each item.
- [ ] Obtain explicit approval to declare the release production-ready.
