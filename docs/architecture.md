# Architecture

TraceImpact is a Python library and CLI that turns PostgreSQL execution plans,
benchmark measurements and baselines into evidence-backed performance findings.
This document describes the module layout, data flow, core data structures and
the reasoning behind the main design decisions.

## Design goals

1. **PostgreSQL-first, database-extensible.** Execution plans are normalised
   into a database-agnostic intermediate representation (`PlanIR`); PostgreSQL
   is the first adapter behind a small `DatabaseAdapter` interface.
2. **Local-first.** SQLite metadata store, local reports, no network calls.
   The optional REST API binds to `127.0.0.1` by default.
3. **Evidence over intuition.** A regression needs a meaningful latency,
   buffer, plan or estimate signal *and* statistical support before it is
   reported as a regression rather than noise.
4. **Safe by default.** Benchmarks never persist writes, and TraceImpact never
   mutates a non-isolated target database unless explicitly told to.
5. **Preserve the architecture for future intelligence.** Workload
   intelligence, write-cost-aware index analysis, code-to-query attribution and
   performance causality are first-class layers, not afterthoughts.

## High-level flow

```
query files (.sql) ──► SQL parser ──► Query (sql, normalized_sql, fingerprint, params)
                                          │
                                          ▼
migrations + seed ──► Isolation provider ──► benchmark executor ──► BenchmarkRun
 (scratch / docker / none)                     (EXPLAIN + timings)     │
                                                                       ├──► SQLite store (runs)
                                                                       ├──► baselines (content-addressed)
                                                                       ├──► diagnostics + index advisor
                                                                       └──► compare vs. baseline
                                                                                │
                                                                                ▼
                                                                       ComparisonReport
                                                                       (scores, stats, causality)
                                                                                │
                                                                                ▼
                                                                       reports (HTML/JSON/MD)
                                                                       + gate exit code
```

## Package layout

```
src/traceimpact/
├── config.py                 # pydantic settings, env expansion, dotenv, default template
├── errors.py                 # domain error hierarchy with stable exit codes
├── git_utils.py              # git metadata, refs, file-at-ref and diff helpers
├── discovery.py              # read-only project/DB discovery, URL validation, connection hints, config generation
├── version.py                # single source of the package version (dynamic in pyproject)
├── __main__.py               # `python -m traceimpact` entry point
├── models/                   # pydantic data models shared across layers
│   ├── query.py              # Query, parameter combinations
│   ├── plan.py               # PlanIR, PlanNode, PlanDiff, NodeChange
│   ├── benchmark.py          # BenchmarkRun, QueryMetrics, LatencyStats, BufferStats
│   ├── baseline.py           # Baseline, BaselineSummary
│   ├── diagnostics.py        # DiagnosticFinding
│   ├── index.py              # IndexRecommendation, ExistingIndex, IndexReport
│   ├── regression.py         # RegressionFinding, ComparisonReport, Diagnosis
│   ├── report.py             # AnalysisReport
│   ├── impact.py             # ImpactRecord, FixCandidate, VerificationResult, CompositionResult,
│   │                         #   LockRisk, LockProbeResult, SchemaDriftReport, trade-offs
├── workload.py           # WorkloadEntry, WorkloadProfile, WorkloadReplayResult
│   └── runtime.py            # RuntimeCapture, RuntimeRequest, QueryEvent, RuntimeAnalysis, comparison models
├── sql/
│   ├── parser.py             # splitting, directives, placeholders, normalisation, fingerprints
│   ├── patterns.py           # SQL anti-pattern analysis (sqlglot AST)
│   ├── query_files.py        # loading .sql files and globs into Query objects
│   └── dependencies.py       # column/table dependencies and schema-change parsing
├── adapters/
│   ├── base.py               # DatabaseAdapter interface + shared dataclasses (incl. CatalogSnapshot)
│   ├── __init__.py           # adapter registry / factory
│   └── postgres/
│       ├── adapter.py        # EXPLAIN, measurement, catalog introspection, HypoPG
│       └── plan_parser.py    # PostgreSQL JSON plan → PlanIR
├── analysis/
│   ├── statistics.py         # latency stats, IQR outliers, Welch, Mann-Whitney, Cohen's d
│   ├── plan_diff.py          # structural plan comparison
│   ├── diagnostics.py        # plan-rule diagnostics + SQL pattern findings
│   ├── causality.py          # layered regression diagnosis + operator attribution
│   ├── regression.py         # scoring, classification, run comparison
│   └── index_advisor.py      # index recommendations, redundancy, HypoPG verification
├── benchmark/
│   ├── profiles.py           # named sampling profiles + warm/cold cache policy
│   ├── executor.py           # warmup/iterations/concurrency, plan capture
│   ├── orchestrator.py       # query expansion, isolation + migrations + seed + run
│   ├── isolation.py          # scratch / docker / none providers
│   ├── seeding.py            # migration + seed application
│   ├── index_test.py         # before/after index measurement (read + write cost)
│   ├── write_cost.py         # storage estimate, heuristic + empirical write overhead
│   └── workload.py           # pg_stat_statements profiling + replay
├── storage/
│   ├── ids.py                # content-addressed baseline and impact ids
│   └── sqlite_store.py       # SQLite store: baselines, labels, runs, comparisons, reports,
│                             #   impacts, fix candidates, verifications
├── code_attribution/
│   ├── extractor.py          # Python AST + ORM builder reconstruction (SQLAlchemy/Django),
│   │                         #   C#/EF Core raw SQL + LINQ reconstruction
│   └── mapper.py             # qid / fingerprint mapping, diff parsing, change attribution
├── impact/
│   ├── catalog.py            # versioned schema catalog from ordered migrations + diffs
│   │                         #   (advanced DDL, normalization, identifier rewrites, notes)
│   ├── dynamic.py            # dynamic/conditional procedural SQL guard analysis
│   ├── drift.py              # live/replayed introspection vs migration catalog drift
│   ├── analyzer.py           # migration planning, query attribution, risk/priority, impact records
│   ├── candidates.py         # fix candidate generation (restore/create index, ANALYZE)
│   ├── composition.py        # multi-fix composition, compatibility/redundancy checks
│   ├── locks.py              # static DDL lock/rewrite classifier + empirical lock probe
│   ├── selection.py          # base-ref resolution, changed files, changed-query selection
│   └── verify.py             # counterfactual before/after verification + trade-offs
├── ci/
│   ├── context.py            # PR/CI context detection (GitHub Actions, GitLab CI, local)
│   ├── provider.py           # provider-neutral interface + resolution
│   ├── http.py               # shared stdlib HTTP transport (no extra dependency)
│   ├── github.py             # GitHub Checks API + idempotent PR comment
│   ├── gitlab.py             # GitLab commit status + idempotent MR note
│   └── summary.py            # Markdown/terminal check summaries
├── runtime/                  # opt-in application runtime observation
│   ├── recorder.py           # RuntimeRecorder, request scopes, privacy-safe normalisation, keyed bindings
│   ├── analyzer.py           # endpoint/query/request analysis, N+1 classification and quantification
│   ├── compare.py            # before/after capture comparison verdicts and evidence
│   ├── capture.py            # capture JSON I/O and stored:LABEL resolution
│   └── integrations.py       # SQLAlchemy events, DB-API proxy, Django execute_wrapper, WSGI/ASGI middleware
├── reporting/
│   ├── renderers.py          # terminal, Markdown, HTML, JSON renderers
│   └── templates/            # report.html, report.md (Jinja2)
├── cli/
│   ├── main.py               # Click group, domain error → exit code mapping
│   ├── helpers.py            # shared CLI helpers
│   └── commands/             # core, baseline, index, workload, code, serve,
│                             #   scan, check, impact, drift, verify, runtime
└── api/
    └── app.py                # optional FastAPI application
```

## Core data structures

### `Query`

Produced by the SQL parser. Carries:

- `sql` — executable SQL with the `traceimpact:qid` tag block kept in place;
- `normalized_sql` — canonical form with comments stripped and all literals and
  placeholders replaced by anonymous placeholders;
- `fingerprint` — 16 hex chars of `sha256(normalized_sql)`. Literal SQL,
  `:name`, `%(name)s`, `%s` and `$1` forms of the same statement share one
  fingerprint;
- `name`, `description`, `tags`, `params` (from directives);
- `comment_qid` — the value of `/* traceimpact:qid=<id> */` if present;
- `parameter_names` — named `:param` placeholders outside quotes/comments.

`Query.id` is the `qid` tag if present, otherwise the declared name (or
`query_N`). `param_combinations()` expands `-- params` / `-- param-set` /
`-- param` into one dict per parameter set; `expand_queries()` in the
orchestrator appends `#1`, `#2`, … to the id and name when a query has more
than one combination.

### `PlanIR`

`adapters/postgres/plan_parser.py` converts `EXPLAIN (ANALYZE, BUFFERS,
FORMAT JSON)` output into a `PlanIR`:

- `root: PlanNode` — recursive tree. Every node has `path` (`""` for the root,
  `"0"`, `"1"`, `"0.0"`, … for descendants), `node_type`, optional
  `relation_name` / `alias` / `index_name` / `join_type`, planner estimates
  (`startup_cost`, `total_cost`, `plan_rows`, `plan_width`), actual metrics
  (`actual_startup_time`, `actual_total_time`, `actual_rows`, `actual_loops`),
  buffer counters (shared/local/temp hit/read/dirtied/written), filter and
  condition strings, sort/group keys, strategy details and `extra` for
  adapter-specific fields.
- Top-level `planning_time_ms`, `execution_time_ms`, `pg_version`, `source`.
- `raw` preserves the original JSON when available.

Derived helpers:

| Helper | Meaning |
|---|---|
| `buffer_totals()` | Sums each buffer counter across the tree. |
| `structure_signature()` | Canonical string of node types, relations, indexes and join types. |
| `plan_fingerprint()` | 16-hex-char hash of the structure signature. |
| `max_row_estimate_error()` | Worst q-error across nodes (`max(actual/est, est/actual)`). |
| `PlanNode.self_time_ms` | Approximate per-node time (total minus children). |
| `PlanNode.buffer_reads` | Shared + local + temp read blocks. |

### Benchmark models

- `LatencyStats`: count, min, max, mean, median, p50/p95/p99, stdev.
- `BufferStats`: shared/local/temp hit/read/dirtied/written counters.
- `QueryMetrics`: one measured query entry — ids, SQL, params, raw latency
  samples, `stats`, plan (`PlanIR`), buffers, rows returned, throughput,
  execution/planning time, error, metadata.
- `BenchmarkRun`: run id, timestamp, kind (`benchmark`, `analyze`, `compare`,
  `baseline`, `index`, …), environment, git commit/branch, config hash,
  dataset size, concurrency, queries, duration, metadata (including database
  context: relation stats + existing indexes).

### Baselines

`Baseline` embeds a successful `QueryMetrics` plus identity fields. Its `id` is
content-addressed over `query_id`, `query_fingerprint`, `plan_fingerprint`,
`git_commit`, `environment`, `schema_version` and `config_hash` (16 hex chars).
Re-saving an identical baseline is idempotent; a different parameter-set
variant (`query#1` vs `query#2`) gets a distinct baseline.

Labels live in a separate `baseline_labels` table. Saving under a label with
`replace_label=True` moves the label to the new baselines while old baselines
remain addressable by id.

### Regression models

`RegressionFinding` holds before/after latency, buffer reads, plan diff,
statistical values, score, severity, confidence, classification, reasons and a
`Diagnosis`. `ComparisonReport` aggregates findings, counts and a verdict.

## SQL processing

### Splitting and directives

`split_sql_statements()` is a state machine that respects single/double quotes,
`--` and nested `/* */` comments, dollar-quoted strings and `;`. Leading
comments of each statement are parsed for directives:

| Directive | Effect |
|---|---|
| `-- name: <name>` | Query id/name (unless a `qid` tag overrides the id). |
| `-- description: <text>` | Human description. |
| `-- params: key=v1,v2,v3` | One parameter set per value; values are coerced to int/float/bool/null. |
| `-- params-json: [...]` | Explicit JSON list of parameter dicts. |
| `-- param-set: a=1,b=x` | Repeatable; each line is one parameter set. |
| `-- param: a=1,b=x` | Repeatable; all lines together form a single parameter set. |
| `-- tag: key=value` or `-- tag: name` | Free-form tags (`name` → `"true"`). |

Placeholders `:name` are converted to psycopg2 `%(name)s` only in code regions
(never inside literals, comments, dollar-quoted bodies or `::` casts).

### Normalisation and fingerprinting

`normalize_sql()` parses with `sqlglot` (PostgreSQL dialect) and replaces
every literal, named placeholder and positional parameter with an anonymous
placeholder, then serialises with `normalize=True` and without comments. A
regex fallback handles SQL that sqlglot cannot parse. Literal redaction is
shared with runtime capture: `redact_sql_literal()` handles standard strings,
`E''`/`B''`/`X''`/`U&''`/`N''` prefixed strings, dollar-quoted strings,
numbers and placeholder forms (`%s`, `%(name)s`, `?`, `:name`, `$N`), preserves
`::` casts and double-quoted identifiers, and drops an unterminated literal
rather than leaking it. The fingerprint is the first 16 hex characters of the
SHA-256 of that canonical string.

### SQL anti-pattern analysis

`sql/patterns.py` inspects the sqlglot AST and emits `SqlPattern` findings:

| Code | Severity | Trigger |
|---|---|---|
| `select_star` | info | `SELECT *` |
| `leading_wildcard_like` | warning | `LIKE`/`ILIKE` pattern starting with `%` or `_` |
| `function_on_column` | warning | function wrapping a column in `WHERE` (ignores `now()`, `random()`, …) |
| `not_in` | info | `NOT IN (...)` |
| `or_in_where` | info | `OR` predicates in `WHERE` |
| `missing_limit` | info | `ORDER BY` without `LIMIT` |
| `large_offset` | warning | `OFFSET >= 1000` |
| `order_by_random` | warning | `ORDER BY random()` |
| `large_in_list` | warning | `IN` list with more than 100 values |
| `join_without_condition` | warning | `JOIN` without `ON`/`USING` (not `CROSS JOIN`) |
| `subquery_in_where` | info | subquery inside `WHERE` |
| `repeated_subquery` | warning | identical subquery appears more than once |
| `select_distinct` | info | `SELECT DISTINCT` |

### Dependencies and schema changes

`sql/dependencies.py` resolves tables/columns referenced by a query and parses
migration-like SQL (`CREATE INDEX`, `DROP INDEX`, `DROP TABLE`, `ALTER TABLE
… DROP COLUMN`, `ALTER COLUMN … TYPE`) into structured schema changes. These
feed diagnostics, index coverage checks and (future) migration-risk analysis.

## Database adapters

`adapters/base.py` defines the abstract `DatabaseAdapter` (`connect`, `close`,
`server_version`, `explain`, `measure`, `execute`, `execute_script`,
`list_indexes`, `relation_stats`, `has_extension`, plus a default
`timed_execute`) and shared dataclasses (`ExecutionMeasurement`,
`RelationStats`). The PostgreSQL adapter implements that interface and adds a
few PostgreSQL-specific capabilities (`list_tables`, `measure_write_cost`,
`explain_with_hypothetical`, `explain_with_hypothetical_pair`,
`hypopg_status`, `ensure_hypopg`, `server_version_num`, `has_hypopg`,
`has_pg_stat_statements`):

| Method | Behaviour |
|---|---|
| `connect` / `close` | Manage a psycopg2 connection with connect timeout; failures are redacted and connections are closed even when setup errors occur. |
| `server_version` / `server_version_num` | Server version info (e.g. `16.11`, `160011`). |
| `explain(sql, params, analyze, buffers, verbose, rollback)` | Runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` in a transaction that is always rolled back, parses into `PlanIR`. |
| `measure(sql, params)` | Executes and times the statement, fetches rows, then rolls back. Never commits. |
| `execute(sql, params)` | Executes and **commits** (used for DDL/setup). |
| `execute_script(sql_text)` | Splits and executes a script, commits. |
| `measure_write_cost(sql, index_ddl, …)` | Measures a write statement before/after creating an index inside a rolled-back transaction. |
| `list_tables` / `list_indexes` / `relation_stats` | Catalog introspection (`pg_class`, `pg_index`, `pg_attribute`, relation size). |
| `has_extension(name)` | `pg_extension` lookup. |
| `hypopg_status` / `has_hypopg` / `ensure_hypopg(allow_create=False)` | Distinguish HypoPG server availability from installed state, validate functions/diagnostics, and create the extension only when `allow_create=True` (isolated throw-away databases; never user databases). |
| `explain_with_hypothetical_pair(sql, index_ddl, params)` | Matched fresh before/after `EXPLAIN` plans with `hypopg_create_index()` (strictly validated DDL passed as a bound parameter); hypothetical indexes are always reset before and after, including on errors. |
| `explain_with_hypothetical(sql, index_ddl, params)` | Compatibility wrapper returning the hypothetical plan after the same validation/reset lifecycle. |
| `list_hypothetical_indexes` / `reset_hypothetical_indexes` | Session-local `hypopg_list_indexes`/`hypopg_reset` helpers; reset failure closes the session. |

`adapters/__init__.py` exposes `create_adapter(dsn, adapter="postgres", …)`;
adding a database means implementing the interface and registering it there.
`plan_parser.py` is the only PostgreSQL-specific plan code.

## Benchmarking

### Executor (`benchmark/executor.py`)

For each expanded query entry:

1. **Plan capture** — `EXPLAIN (ANALYZE, BUFFERS)` in a rolled-back transaction
   (records plan, buffers, execution/planning time, rows returned). Syntax or
   missing-relation errors surface immediately as query errors.
2. **Warmup** — `warmup` executions via `measure()`.
3. **Measured iterations** — `iterations` executions via `measure()`, either
   sequentially on one connection or across `concurrency` worker threads, each
   with its own adapter from `adapter_factory`.
4. **Statistics** — raw latencies are kept; IQR outlier trimming is applied
   for the summary when at least 8 samples exist (`trim_outliers`). Throughput
   is computed from the raw samples.

### Orchestrator (`benchmark/orchestrator.py`)

`run_benchmark()` resolves the DSN (override → config → `TRACEIMPACT_DATABASE_URL`
→ `DATABASE_URL`), expands parameter sets and iterates over dataset sizes. For
each size it:

- **isolated run** (`scratch`/`docker`): applies `migrations_dir` (with
  include/exclude filters), runs `seed_script` or `seed_sql` with
  `TRACEIMPACT_DATABASE_URL` (and `TRACEIMPACT_DATASET_SIZE`), benchmarks, and for
  subsequent dataset sizes resets the schema (`DROP SCHEMA public CASCADE;
  CREATE SCHEMA public;`) before re-applying migrations.
- **non-isolated run** (`isolation.mode: none`, or `--no-isolation`): runs
  against the target database as-is. Migrations and seeding are **skipped**
  unless `benchmarks.setup_target: true` (or an explicit API argument).

`run_benchmark_on_adapter()` collects database context (relation stats and
indexes for every table) once per run and benchmarks every entry, never
aborting the whole run because of one failing query.

### Isolation providers (`benchmark/isolation.py`)

| Mode | Behaviour | Requirements |
|---|---|---|
| `scratch` | Creates `traceimpact_<random>` on the same server via the maintenance database (`isolation.database`, default `postgres`), drops it afterwards (terminates sessions first). | `CREATEDB` privilege. |
| `docker` | Starts an ephemeral container (`isolation.docker_image`, default `postgres:16`) with `docker run -d` (no `--rm`), random loopback port and random per-session password passed via environment; bounded startup/port/readiness polling reports redacted diagnostics on failure; force-removes the container (`docker rm -f`) on success, errors and interruption. | Docker CLI/daemon and image. |
| `none` | Uses the configured database directly. | — |

`isolation.keep: true` leaves the scratch database or ready Docker container
in place for debugging; failed container startups are still removed.
`--no-isolation` forces `none` for a single command. Docker session teardown
and scratch database drops run in `finally` on success, errors and
interruption, retry cleanup where safe and report redacted cleanup failures
without masking the original error.

### Index testing (`benchmark/index_test.py`)

`test_index()` selects a candidate (recommendation, custom DDL, or stored-run
plan) and:

1. runs the affected queries before the index (or uses stored baseline plans
   when `prepare=False`);
2. creates the index in the isolated database (in `none` mode an external
   target is only touched with `--allow-external`, and the index is dropped
   afterwards);
3. re-runs the queries, and optionally measures write overhead with
   `--write-sql` via `measure_write_cost()`;
4. records storage estimate (from live relation stats), heuristic write
   overhead (when no `--write-sql` is given) and trade-off notes.

`measure_write_cost()` executes raw SQL and does not translate `:name`
placeholders, so `--write-sql` must be literal/self-contained SQL.

## Analysis

### Plan diff (`analysis/plan_diff.py`)

`diff_plans()` compares two `PlanIR` trees and reports:

- scan-strategy changes for relations whose scan node changed (e.g. Index Scan
  → Seq Scan, index name changes),
- join-strategy changes,
- added/removed nodes and node-type changes,
- per-operator buffer/row changes,
- execution/planning time and shared-read deltas,
- row-estimate error before/after.

`is_worsening_scan_change()` / `is_improving_scan_change()` rank scan
strategies (Seq Scan worst, Index Only Scan best).

### Diagnostics (`analysis/diagnostics.py`)

`analyze_plan(plan, thresholds)` walks the plan and emits findings:

| Code | Trigger |
|---|---|
| `repeated_seq_scan_in_loop` | Seq Scan executed many times inside a nested loop. |
| `seq_scan_large_table` / `seq_scan_full_table` / `seq_scan_small_table` | Seq Scan classified by rows/relation size. |
| `row_estimate_mismatch` | q-error above `row_estimate_error` (default 10). |
| `nested_loop_many_iterations` | Nested loop with loops above `nested_loop_loops` (default 1000). |
| `sort_spills_to_disk` | Sort with temp blocks above `sort_spill_blocks`. |
| `hash_spills_to_disk` | Hash/Hash Join/HashAggregate spilling to temp. |
| `index_scan_many_filtered_rows` | Index scan discarding many rows via filter. |
| `high_buffer_reads` | Node with buffer reads above `buffer_reads_warning` (default 1000). |

`analyze_sql()` adds `SqlPattern` findings converted to `DiagnosticFinding`
objects with the same `pattern.code`.

### Regression scoring (`analysis/regression.py`)

`compare_query(baseline, current, thresholds, regression_config)` computes:

1. **Latency delta** on p95. `latency_component = clamp(delta% / (latency_pct *
   2))`.
2. **Buffer-read delta** (shared reads, or derived from the current plan).
   `buffer_component = clamp(delta% / (buffer_read_pct * 2))`, requiring at
   least 10 additional reads.
3. **Plan component**: worsening scan change = 1.0; join-strategy change = 0.6;
   structural change = 0.4; other scan changes without improvement = 0.2.
4. **Estimate component**: `clamp(log10(after_error) / 3)` when the after
   error exceeds `row_estimate_error` and is more than 2× the before error.

```
raw_score = 0.45·latency + 0.25·buffers + 0.20·plan + 0.10·estimates   (configurable)
score     = clamp(raw_score × score_scale) × 100
```

- **Severity** starts from the latency delta (`>= latency_pct` → warning,
  `>= 2× latency_pct` → critical), is raised by scan changes
  (`thresholds.scan_change`), join changes (`thresholds.join_change`), strong
  buffer signals and the score (`warning_score` 35, `critical_score` 70).
- **Statistics** (when both sides have at least `min_iterations_for_stats`,
  default 5): Welch's t-test and Mann-Whitney U (the smaller p-value is used),
  Cohen's d effect size. A finding is statistically significant when
  `p < p_value` and `|d| >= min_effect`. Below the sample threshold the score
  still works, but confidence is capped at `medium`/`low`.
- **Confidence**: `high` when statistically significant with enough samples,
  `medium` with partial evidence, otherwise `low`.
- **Classification**:
  - `regression` — warning/critical severity *and* a worsening signal
    (latency delta ≥ threshold, worsening scan change, strong buffer or
    estimate signal);
  - `improvement` — improving signal without a worsening signal;
  - `noise` — |latency delta| ≥ 5%, not statistically significant and no plan
    change;
  - `unchanged` — everything else. Informational threshold severities
    (e.g. `scan_change: info`) are preserved here.
- **Reasons** list every contributing signal in human-readable form.
- **Diagnosis** is produced by `causality.diagnose_regression()`.

`compare_run(baselines, run)` matches each current query to a baseline by
`query_id` first and then by fingerprint (`match_by_fingerprint=True`), marks
unmatched current queries as `new`, and marks baselines absent from the run as
`missing` (a baseline whose fingerprint still matches a current query is not
reported as missing). Verdicts: `fail` if any critical finding, `warn` if any
warning, otherwise `pass`. Counts include per-classification and per-severity
totals.

### Causality (`analysis/causality.py`)

`diagnose_regression()` layers attribution from most to least specific:

1. **Code-level** — changed file/commit hints (`code_match`, `changed_files`).
2. **Plan-level** — scan/join strategy changes, row-estimate shifts, buffer
   deltas.
3. **Operator-level** — `attribute_operators()` matches nodes between plans by
   `(node_type, relation)` and ranks them by buffer-read delta (with time
   delta as a tie-breaker).
4. **Statistical** — significance/effect size passed in from the scorer.

The result is a `Diagnosis` with `root_cause`, `summary`, `confidence`,
`evidence`, `factors` and `operator_attribution`.

### Index advisor (`analysis/index_advisor.py`)

`recommend_indexes(queries, plans, existing_indexes, adapter, use_hypopg,
params_by_query)` analyses query ASTs and plans:

- **Composite B-tree** — equality predicates first, then a range predicate,
  then `ORDER BY` columns (capped at 3 columns), e.g.
  `(customer_id, created_at)` or `(status, created_at)`.
- **Single-column B-tree** — range filters, join keys, standalone
  `ORDER BY`/`GROUP BY` columns.
- **Trigram GIN** — leading-wildcard `LIKE`/`ILIKE` (`gin_trgm_ops`, requires
  `pg_trgm`).
- **Coverage rules** — candidates already covered by an existing index
  (same or prefix columns, matching method) are dropped; existing indexes that
  are redundant (duplicate or a prefix of another index) are flagged.
- **Prefix dedupe** — a single-column candidate that is a prefix of a
  recommended composite is dropped.
- **Partial and expression candidates** - partial indexes for selective
  predicates and expression indexes for supported
  expression predicates where the AST can be expressed safely.
- **HypoPG verification** - when available and enabled, each candidate is
  parsed/validated as a single `CREATE INDEX` and verified with a matched fresh
  before/after hypothetical `EXPLAIN`; results carry `hypothetical_tested`,
  `read_cost_before/after`, `estimated_read_improvement_pct`,
  `expressions`/`predicate` and explicit notes. Non-btree methods not supported
  by HypoPG (GIN/GiST/SP-GiST) are skipped with a note rather than sent to
  HypoPG. Verification failures fall back to heuristics per candidate and never
  create physical indexes on user databases; hypothetical indexes are always
  reset and are never reported as physical indexes.
- **Write cost** — `apply_heuristic_write_cost()` estimates storage
  (`estimate_storage_mb`) and a qualitative write-overhead percentage;
  `summarise_write_cost()` turns an empirical before/after measurement into a
  percentage plus notes.

Recommendations carry table, columns, method, SQL DDL, benefit
(`high`/`medium`/`low`), confidence, reason, related queries, and optional
storage/write fields.

## Storage (`storage/sqlite_store.py`)

SQLite at `metadata.path` (default `.traceimpact/traceimpact.db`), WAL-friendly
with a 30 s busy timeout. Tables:

| Table | Contents |
|---|---|
| `baselines` | Content-addressed baseline rows with summary columns + full JSON `data`. |
| `baseline_labels` | `(label, baseline_id)` bindings with timestamps. |
| `runs` | Benchmark runs (summary columns + full JSON `data`). |
| `comparisons` | Comparison reports (verdict, label, environment + JSON `data`). |
| `reports` | Report metadata (kind, format, path, JSON metadata). |
| `impacts` | Version-aware impact records (schema versions, git commit, query fingerprints, changes, affected queries, summary + full JSON `data`). |
| `fix_candidates` | Candidate fixes per impact (kind, SQL, targets, rationale, status, `verification_id`). |
| `verifications` | Counterfactual verification results (verdict, baseline, before/after metrics, trade-offs + full JSON `data`). |
| `runtime_captures` | Additive (Stage 5) saved runtime captures: label, capture id, timestamp, JSON snapshot and latest analysis JSON. Created with `CREATE TABLE IF NOT EXISTS` so pre-0.5.0 databases upgrade on open; existing tables and `stats()` shape are unchanged (`runtime_stats()` reports the count). |

`resolve_baselines(ref)` resolves `None`/`"latest"` (latest per query id), a
label (latest per query id among bindings), or a single baseline id. Label
resolution orders by creation time ascending so later baselines win.

Impact ids are content-addressed via `compute_impact_id` (schema version,
previous schema version, git commit, query fingerprints, changes). Re-saving
the same impact preserves candidate statuses and verification links, and
`get_impact` overlays the current candidate status/verification id from
`fix_candidates`.

`export_baselines(label=...)` returns full baseline dictionaries suitable for
`baseline import` (array or `{"baselines": [...]}`).

## Reporting

`reporting/renderers.py` renders `AnalysisReport` to:

- **terminal** — rich panels/tables (progress, counts, findings, diagnostics,
  index recommendations);
- **Markdown** (`templates/report.md`) — summary counts, comparison table,
  per-finding details with diagnosis, diagnostics, index recommendations,
  plan diff highlights;
- **HTML** (`templates/report.html`) — self-contained styled report with the
  same sections;
- **JSON** — the full serialised report.

Report kinds: `analysis` (also written as `analyze`), `benchmark`,
`comparison` (also written as `compare`), `gate`, `index` and `report`.
Stored benchmark runs carry their own kind (`benchmark`, `analyze`, `compare`,
`baseline`, `index`).

## Code-to-query attribution

- `extractor.py` walks Python ASTs and extracts SQL from:
  - raw DB-API calls — `cursor.execute("SELECT …")`, `conn.execute(…)`;
  - SQLAlchemy — `text("SELECT …")` and `session.execute(text(…))`;
  - Django — `Model.objects.raw("SELECT …")`;
  - generic repository helpers that receive a SQL string literal
    (e.g. `self._fetch("SELECT …")`, `repo.query("SELECT …")`);
  - ORM builder chains, reconstructed to representative PostgreSQL SQL when
    the chain is translatable (`_build_sqlalchemy` for `select()`/`query()`
    projections, joins, filters, ordering, grouping/having, distinct, limits
    and offsets; `_build_django` for QuerySet filters/exclude, ordering,
    slicing and simple projections). Untranslatable projections, filters,
    joins, expressions, `Q` objects, positional args, unknown lookups, relation
    traversal and annotations are refused (no SQL) instead of emitting
    misleading SQL; non-SQL builder calls remain `orm_builder` markers.
- C# extraction (`extract_queries_from_csharp`) recognises EF Core raw SQL
  methods (`FromSqlRaw`, `ExecuteSqlRaw`, `SqlQueryRaw`, …) with regular or
  interpolated strings (interpolations become `@pN` placeholders) and common
  EF Core LINQ chains (`Where`, `OrderBy`, `ThenBy`, `Take`, `Skip`, `Select`,
  `Count`, `Any`, `First`, `Find`, …). It refuses untranslatable predicates
  (remaining method calls, leftover lambda parameters, interpolated-string
  predicates), unparseable `OrderBy`/`Select`, non-integer `Take`/`Skip`,
  non-literal `Find` args, OR predicates are parenthesised, and chains need
  EF/database-receiver evidence so arbitrary C# enumerables are ignored.
- Each `ExtractedQuery` records file, line, function, class, kind, ORM, qid
  (from a `/* traceimpact:qid=… */` tag in the SQL or a nearby
  `# traceimpact:qid=…` comment), language and fingerprint. A prose guard
  (`_looks_like_sql`) avoids treating documentation strings that merely start
  with a SQL verb as SQL. `code.languages` selects Python and/or C# (`csharp`
  aliases `c#`, `cs`, `dotnet`, `efcore`); `scan`/`init` detect C#/.NET
  projects and generate `languages: ["python", "csharp"]`.
- `mapper.py` maps each benchmark `Query` to extracted locations:
  1. **qid match** — the query carries `/* traceimpact:qid=<id> */` or the
     source contains a tag with the query's id;
  2. **fingerprint match** — normalized SQL fingerprints are equal.
  `tag_sql()` and `strip_qid()` insert/remove qid comments;
  `parse_unified_diff()` and `attribute_changes()` map unified diffs to
  changed queries; the impact engine and `check` use them for change
  attribution.

## Workload intelligence

- `workload profile` reads `pg_stat_statements` (PostgreSQL 13+ column names
  or older fallbacks), filters by database and `min_calls`, orders by total
  execution time, and computes time/buffer shares over the captured top
  entries. Output: `WorkloadProfile` JSON or table.
- `replayable_entries()` filters out statements with `$1`/`$2` bind
  parameters, session/transaction control (`SET`, `SHOW`, `BEGIN`, `COMMIT`,
  `PREPARE`, …) and DDL (`CREATE`, `ALTER`, `DROP`, `TRUNCATE`, …), so replay
  only exercises query traffic.
- `workload replay` runs the profile with N worker threads (each with its own
  connection), fixed iterations or a duration, in isolation by default
  (migrations + seed applied to the scratch database first). Every statement is
  executed through `measure()` and rolled back.

## Discovery and onboarding (`discovery.py`)

`traceimpact scan` and `traceimpact init` share a read-only discovery pass:

- detects frameworks/ORMs and migration tools from manifests and layout
  (Django, Flask, FastAPI, SQLAlchemy, Alembic, Prisma, TypeORM, Sequelize,
  Knex, Drizzle, node-postgres, Rails, Go SQL);
- finds SQL query files, extracts SQL embedded in Python code, locates
  migration directories and seed scripts;
- collects PostgreSQL URL candidates from the environment, `.env`, an existing
  config, `alembic.ini`, Django settings and docker-compose files;
- optionally probes a candidate with a read-only connection (`--check-db`).

No project code is executed and no database is modified. Credentials are
masked via `mask_dsn` in human and JSON output. `init` writes a commented
`traceimpact.yml` tailored to what was found, exports embedded SQL to
`queries/discovered.sql` when no query files exist, and falls back to
`queries/example.sql` with `--example`.

## Change impact engine (`impact/`)

The impact engine connects code, SQL and schema changes to benchmark queries
without requiring a live database:

1. **Versioned schema catalog** (`catalog.py`): ordered migrations (from the
   base ref and/or the working tree, or explicit files, with UTF-8 BOM
   stripped) are parsed with the existing statement splitter and
   `parse_schema_changes` into tables, columns, indexes and constraints.
   Diffing previous vs current catalogs recovers the table/columns/definition
   of dropped indexes, type changes, constraints and renames. `schema_version`
   is a content hash of the catalog. `dynamic.py` scans procedural/dynamic
   migration bodies (literal-masked `IF`/`ELSIF`/`ELSEIF`/`WHEN`/`ELSE`/`END IF`
   guards and `EXECUTE`) and annotates each DDL/EXECUTE occurrence with its
   innermost guard condition, keeping dynamic/conditional notes on the catalog
   and changes instead of silently asserting a static schema.
2. **Migration planning** (`analyzer.py`): determines which migrations were
   added/changed relative to a base ref (or explicit files), including the
   "no migration changed" case. Base-ref files are read with git helpers
   (`git ls-tree` / `git show`).
3. **Attribution**: changed SQL files, migration SQL and Python application
   code are attributed to configured queries using SQL fingerprints, table
   dependencies (`extract_dependencies`), `map_queries_to_code` and
   `attribute_changes`. Each affected query gets reasons, source references,
   risk level and a re-benchmarking priority; affected tables, columns,
   indexes and constraints are listed.
4. **Fix candidates** (`candidates.py`): deterministic candidates tied to the
   impact id — restore a dropped index with its recovered definition, create
   missing indexes via the index advisor, or `ANALYZE`. Candidates are
   hypotheses, never applied automatically.
5. **Persistence**: `ImpactRecord`s are stored with a content-addressed id;
   re-saving the same impact preserves verification status of candidates.

`traceimpact impact analyze|list|show|candidates|compose|delete` exposes this as
a CLI; `traceimpact check` uses `selection.py` to pick only affected queries for
a PR.

**Live introspection and drift** (`drift.py`, `adapters/postgres/adapter.py`):
`DatabaseAdapter.introspect_catalog()` reads tables, columns, constraints and
indexes from the live PostgreSQL catalogs for the selected schemas. `drift.py`
builds the expected catalog from migrations (all migrations by default) and
compares it with the live snapshot, reporting missing/extra indexes, columns,
tables, constraints and column type changes with risk/reason. Named live
constraints whose kind is not modelled are ignored (PostgreSQL generates names,
so comparing them would cause false positives). `--replay` applies migrations
to an isolated `scratch`/`docker` database first and introspects that instead,
never mutating the target. Live database names in output mask passwords from
the DSN; password-less URLs are unchanged.

## Counterfactual verification (`impact/verify.py`)

`verify_fix` answers whether a fix resolves a regression and what it costs:

1. resolve target queries (from a candidate, an impact record, explicit query
   ids or the configured workload) and the stored baseline (default
   `ci.baseline`). Repeated `--candidate` ids are composed with
   `composition.py` first: it checks member compatibility (duplicate/conflicting
   index definitions and names), flags redundant members and interactions, and
   produces the combined SQL; incompatible compositions are refused;
2. prepare an isolated database from migrations + seed (scratch/docker), or,
   only with `--allow-external`, accept reversible `CREATE INDEX`/`ANALYZE`
   fixes on a non-isolated target and drop created indexes afterwards;
3. measure the queries before the fix, apply the fix, measure again (optional
   write-cost statement and concurrent load probe with N workers, recording
   both p95 latency and throughput in queries/second);
4. compare both states against the stored baseline with `compare_query` to
   classify regressions/improvements per query;
5. assess lock/rewrite risk statically (`locks.py`: lock mode, blocked
   reads/writes/DDL, rewrite, duration/risk heuristic, recommendation) and,
   in isolated modes unless disabled, empirically probe whether the DDL waits
   on a concurrent writer/reader (bounded lock timeout; probe candidates are
   lock modes that conflict with ordinary traffic; `ANALYZE`'s
   `SHARE UPDATE EXCLUSIVE` is not probed);
6. compute storage estimates/actual `pg_relation_size`, write-cost notes,
   concurrency latency/throughput notes and trade-offs; produce a verdict
   (`resolved`, `partially_resolved`, `not_resolved`, `worse`, `inconclusive`),
   persist it and update the candidate status.

`verify` exits `0` for `resolved`/`inconclusive` and `10` for the other
verdicts. Static lock classification is intentionally conservative/heuristic;
the empirical probe is the real contention signal.

## CI / PR intelligence (`ci/`)

- `context.py` detects GitHub Actions/PR context from `GITHUB_*` variables and
  the event payload, or GitLab CI/MR context from `GITLAB_CI`/`CI_*` variables
  (project id/path, commit SHA, MR IID/target branch, API URL, pipeline
  source), with `TRACEIMPACT_*` overrides for local simulation and a `local`
  fallback. `ci.provider` (`auto|github|gitlab|local|none`) can force a
  provider; `auto` selects GitHub or GitLab when the matching repository/
  project and token are present.
- `selection.py` resolves the base ref, detects changed files (merge-base diff
  + uncommitted/untracked files) and selects affected queries via the impact
  engine.
- `provider.py` defines a provider-neutral publishing interface; `github.py`
  creates/updates a Check run named by `ci.check_name` and one PR comment
  identified by `<!-- traceimpact:summary -->`; `gitlab.py` posts a commit status
  for the pipeline commit and creates/updates one MR note with the same marker
  (updating in place after paginating existing notes). Both use the shared
  stdlib `urllib` transport in `http.py`. Tokens are never serialised into
  reports.
- `summary.py` renders the Markdown/terminal check summary (selection reasons,
  findings, reports, baseline).
- `traceimpact check` orchestrates selection, benchmark/compare, report writing
  and publishing, and exits with the same stable codes as `gate`. Other CI
  providers can implement the same interface without changing `check`.

## Packaging and release

- `pyproject.toml` uses a dynamic version read from `traceimpact/version.py`,
  PEP 639 license metadata (`license = "MIT"`, `license-files = ["LICENSE"]`),
  and ships `reporting/templates/*.html` and `*.md` as package data. Optional
  extras: `api` (FastAPI/uvicorn) and `dev` (pytest/coverage/pyflakes).
  `traceimpact` (console script) and `python -m traceimpact` are equivalent.
- `.github/workflows/release.yml` runs on `v*` tags/workflow dispatch: asserts
  the tag matches `__version__`, builds sdist/wheel with `python -m build`,
  runs `twine check` plus wheel-content/entry-point/legacy-shim/metadata
  checks, smoke tests clean-venv wheel installs (including the deprecated
  `planguard` import/CLI and `migrate --dry-run --json`) on
  Ubuntu/Windows/macOS × Python 3.10/3.13, publishes to PyPI via trusted
  publishing (`pypa/gh-action-pypi-publish` in the protected `pypi`
  environment; tag-only) and creates a GitHub release with the artifacts in
  the `github-release` environment when run from a tag. All repository
  Actions are pinned to immutable commit SHAs and checkouts disable persisted
  credentials.

## Optional REST API

`api/app.py` (`traceimpact serve`, requires the `api` extra) exposes:

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness, project, version. |
| GET | `/api/v1/baselines` | List baselines (`label`, `fingerprint`, `environment`, `limit`). |
| GET | `/api/v1/baselines/{id}` | Baseline detail. |
| DELETE | `/api/v1/baselines/{id}` | Delete a baseline. |
| GET | `/api/v1/runs` | List stored runs. |
| GET | `/api/v1/runs/{id}` | Run detail. |
| GET | `/api/v1/comparisons` | List stored comparisons. |
| GET | `/api/v1/comparisons/{id}` | Comparison detail. |
| GET | `/api/v1/reports` | List stored report metadata. |
| POST | `/api/v1/analyze` | Analyse inline or configured queries. |
| POST | `/api/v1/compare` | Benchmark and compare against a baseline. |
| POST | `/api/v1/explain` | Parse/explain a SQL statement. |
| GET | `/api/v1/report/latest` | Latest report (JSON or HTML via `?format=html`). |
| GET | `/api/v1/impacts` | List stored impact records (`limit`, `schema_version`). |
| GET | `/api/v1/impacts/latest` | Latest impact record. |
| GET | `/api/v1/impacts/{id}` | Impact record detail. |
| DELETE | `/api/v1/impacts/{id}` | Delete an impact record and its candidates/verifications. |
| GET | `/api/v1/impacts/{id}/candidates` | Fix candidates for an impact (`{"candidates": [...]}`). |
| POST | `/api/v1/impact/analyze` | Run impact analysis for explicit changed files/migrations. |
| GET | `/api/v1/verifications` | List stored verification results. |
| GET | `/api/v1/verifications/{id}` | Verification result detail. |

The API binds to `127.0.0.1:8765` by default. A non-loopback bind requires
`--allow-remote` plus a 16+ character `TRACEIMPACT_API_TOKEN`; when the token is
set (locally or remotely) every route requires `Authorization: Bearer <token>`.
Optional `TRACEIMPACT_API_TOKEN` enables bearer auth on loopback. CORS is off
unless explicit non-wildcard `--allow-origin` values are supplied, trusted-host
validation allows loopback by default, and API docs are disabled by default in
remote mode. See [security.md](security.md#api-access-controls).

## Errors and exit codes

`errors.py` defines `TraceImpactError` with `message`, optional `hint` and a
class-level `exit_code`. The CLI group catches domain errors, prints
`Error: …` / `Hint: …`, and exits with the code. `RegressionDetected` carries
the failing findings and uses exit code `10`.

## Stage 4 additions (0.4.0)

### Benchmark reproducibility (`benchmark/profiles.py`)

- Three named profiles bundle sampling policy: `quick` (5 iterations / 1
  warm-up), `standard` (20 / 3) and `thorough` (50 / 10). Precedence is
  explicit CLI flags > profile > config iteration/warm-up values; `standard`
  preserves custom configured iterations/warm-up unless a non-standard profile
  is explicitly selected.
- `benchmarks.cache_mode` (`warm` default, `cold`) is recorded on every run.
  `cold` issues `DISCARD ALL` before a query's warm-up to reset session state
  and cached plans. It is **session-cold only**; PostgreSQL shared buffers and
  the OS page cache are not flushed.
- Each run stores environment metadata under `run.metadata["environment"]`
  (TraceImpact/Python/PostgreSQL versions, platform, profile/cache policy,
  sample counts, concurrency, dataset size, key server settings where
  available).
- `analysis/statistics.py` and `analysis/regression.py` add coefficient of
  variation/noise detection, bootstrap confidence intervals for median change,
  sample-sufficiency handling and inconclusive/low-confidence outcomes.
  Findings keep statistical evidence (p-value, effect size, CI) separate from
  severity, and expose plan/index-structure changes separately from timing
  changes. Comparisons validate environment comparability and annotate
  mismatched environments rather than silently comparing them.

### PostgreSQL schema modeling and dependencies

- `sql/dependencies.py` and `impact/catalog.py` extend the migration catalog
  for complex `CREATE/ALTER TABLE`, generated columns, composite/partial/
  expression/covering indexes, foreign-key actions, check/unique/exclusion
  constraints, partitioned tables and partition bounds, views/materialized
  views, sequences and dependencies. Column/table renames rewrite index
  predicates/expressions/includes, constraint details and generated-column
  expressions (string literals excluded) so renames do not produce false
  drift.
- Unsupported/dynamic/conditional procedural SQL is recorded as notes and
  guard annotations on the catalog/changes; it is never executed or silently
  expanded. `SchemaCatalog.notes` is surfaced in impact and drift reports.
- Dependency extraction separates confirmed `columns` from
  `inferred_columns` (unqualified columns in multi-table queries) and records
  `parse_status`/notes; inferred columns are excluded from confirmed columns.
- `impact/drift.py` normalizes predicates, expressions and partition bounds
  before comparing a migration catalog with live PostgreSQL introspection (or
  an isolated `--replay`), and ignores unmodelled named live constraints.

### ORM support and validation

- The conservative extractor in `code_attribution/extractor.py` reconstructs
  representative SQL for common SQLAlchemy `select()`/`query()`, Django
  QuerySet and EF Core LINQ patterns, and refuses untranslatable constructs
  (subqueries/CTEs, relationship joins, `Q` objects, annotations, relation
  traversal, opaque predicates, unsupported functions and dynamic
  pagination). Source/function/query attribution and qid/fingerprint mapping
  are preserved.
- Supported/refused patterns, runtime-compile validation evidence (SQLAlchemy
  2.0.38, optional Django 6.0.11, EF Core 10 probe) and limitations are
  documented in [orm-support.md](orm-support.md). This is not full framework
  support.

### Onboarding and diagnostics (`discovery.py`, `cli/commands/core.py`)

- `validate_database_url()` normalizes `postgres://` and
  `postgresql+driver://` spellings to `postgresql://`, supports Unix-socket
  host query parameters, and rejects non-PostgreSQL, empty, hostless,
  databaseless or malformed-port URLs with `ConfigurationError` (exit `2`).
  Passwords are masked in errors.
- `connection_failure_hint()` maps common PostgreSQL failures (auth, refused,
  timeout, missing database/role, DNS, SSL, `too many clients`) to actionable
  guidance; it is used by connection paths and `doctor`.
- `traceimpact doctor` reports platform, config, benchmark policy, URL source
  and connectivity, extensions, Docker, git, store, query files, migrations and
  seed scripts, with platform-aware (PowerShell vs POSIX) next steps.

### Architecture decisions

Decisions that bound these layers are recorded in
[docs/adr/](adr/README.md): local-first/SQLite/isolation, external-target
safety, conservative ORM extraction, reproducible benchmarks and schema
modeling uncertainty.

## Stage 5 additions (0.5.0)

### Runtime capture and privacy (`runtime/recorder.py`)

- `RuntimeRecorder` (in-memory, bounded by `max_events`/`max_requests`, with
  request-level sampling) records query events inside `recorder.request(...)`
  scopes. Request context lives in `contextvars`, so concurrent threads and
  async tasks are isolated; nested scopes reuse the outer scope. Executions
  outside a request scope become single-event unattributed records rather than
  synthetic loops. `recorder.finish()` returns a `RuntimeCapture`.
- Each request records the observed endpoint/method, `endpoint_source`
  (`explicit`, `framework_route`, `path_template`, `unattributed`),
  `mapping_source` (`observed` vs `unattributed`), optional status/backend
  labels, wall-clock duration and its query events.
- Each `QueryEvent` stores normalised SQL only (`_normalize_strict` via
  sqlglot; hardened `fallback_normalize_sql` on parse failure), a fingerprint,
  a `shape_key` (normalised SQL with `IN (...)` cardinality collapsed),
  statement type, binding count, an opaque `binding_key`
  (`HMAC-SHA256(per-capture random secret, raw SQL + canonical bindings)[:16]`,
normalisation results are reused via a bounded 512-entry cache keyed by a
SHA-256 digest of the raw SQL so repeated parameterised statements skip the
sqlglot parse without retaining raw SQL/literals in memory,
  never reversible from the exported capture), duration, rows, error class
  name, optional source location and ORM/driver labels. Parameters, raw SQL,
  exception messages and connection strings are never stored.
- Recorder entry points swallow internal errors and increment
  `internal_errors`; the host application's queries, transactions and
  exceptions are not altered. Source capture is opt-in (`capture_source`).
- Capture JSON I/O lives in `runtime/capture.py` (`write_capture`,
  `load_capture_file`, `resolve_capture_ref`); POSIX files are written
  owner-only on a best-effort basis.

### Integrations (`runtime/integrations.py`)

| Integration | API | Mechanism |
|---|---|---|
| SQLAlchemy | `instrument_sqlalchemy(recorder, engine, orm="sqlalchemy", driver=None)` → unsubscribe callable | Lazy `sqlalchemy.event.listen` for `before_cursor_execute`, `after_cursor_execute`, `handle_error` on the engine's `before_cursor_execute` hook set. Successful statements are recorded in `after_cursor_execute`; failures in `handle_error` (error class only); no duplicates. |
| DB-API (psycopg2-style) | `instrument_connection(recorder, connection, orm=None, driver=None)` | Proxy connection/cursor recording `execute`, `executemany`, `callproc` with timings; no-parameter executions record zero bindings. |
| Django | `django_execute_wrapper(recorder)` / `django_instrumentation(recorder, connection)` | Used with Django's `connection.execute_wrapper(...)`; Django stays an application dependency. |
| WSGI | `RuntimeMiddleware(app, recorder, endpoint_resolver=None)` | Resolves endpoint template (resolver, else templated `PATH_INFO`, query string never read), sets status and records exceptions. |
| ASGI | `ASGIRuntimeMiddleware(app, recorder, endpoint_resolver=None)` | Resolves endpoint from resolver, `scope["route"]` template or templated `scope["path"]`; non-HTTP scopes pass through. |
| Generic | `recorder.request(endpoint=..., method=..., endpoint_source=..., backend=...)` | Explicit request scope (`with ... as handle: handle.set_status(...)`). |

All entry points are opt-in and local; no integration opens a database or
network connection of its own.

### Analysis (`runtime/analyzer.py`)

`analyze_capture(capture, min_repetitions=5, min_distinct_bindings=2)` returns
a `RuntimeAnalysis` with:

- `endpoints`: per observed operation (`GET /path` or `(unattributed)`):
  requests, observed duration counts, latency mean/median/p95, summed DB time,
  DB time per request, DB-time share of request latency (where durations
  exist), queries/request, N+1 occurrences, redundant executions/time and
  provenance (`observed` or `unattributed`).
- `queries` and `query_endpoint_map`: query-shape summaries and observed
  query↔endpoint usage (executions, DB time, requests, mapping source).
- `requests`: per-request summaries correlating query count, summed observed DB
  time and request duration (explicitly correlation, not causation; concurrent
  queries can overlap).
- Repeated-pattern classification per request and query `shape_key`:
  - `batched` — any `executemany`/batch marker (never N+1);
  - `below_threshold` — count < `min_repetitions`;
  - `repeated_constant` — count >= threshold with ≤ 1 distinct binding token;
  - `inconclusive_repeat` — count >= threshold and ≥ 2 distinct bindings, but
    variation ratio < 0.5 (confidence `low`, excluded from findings);
  - `n_plus_one` — count >= threshold, distinct bindings >=
    `min_distinct_bindings` and variation ratio >= 0.5. Confidence is `high`
    when ratio >= 0.8, the statement is a successful `SELECT` and captured
    source locations agree (or none were captured); otherwise `medium`.
  Only `n_plus_one` entries appear in `nplusone_findings`; all classes are in
  `repeated_patterns` with reasons/evidence. Per occurrence redundancy is
  `count - 1` executions and `sum(duration) - median(duration)` observed DB
  time; aggregates report occurrences, total/max executions, distinct
  bindings, redundant executions/time, share of captured DB time, observed
  endpoints and sources.
- `notes`: sampling, truncation, unattributed/unscoped requests, threshold
  policy and correlation caveats.

### Comparison (`runtime/compare.py`)

`compare_captures(before, after, min_requests=3, latency_threshold_pct=20.0)`
returns a `RuntimeComparisonReport` keyed by observed operation:

- Structural signals (always compared from observed counts):
  queries/request is material when `abs(delta) >= 0.5` and
  (`abs(delta_pct) >= 10%` or before is zero); N+1 occurrences and redundant
  work are compared directly.
- Timing signals (DB time/request, request-latency median and p95) are compared
  only when both sides meet `min_requests` with observed timings, and the
  material threshold is `latency_threshold_pct` (from `thresholds.latency_pct`);
  otherwise they are reported as insufficient.
- Per-endpoint verdicts: `improved`, `regressed`, `mixed`, `unchanged`,
  `inconclusive`, `not_comparable`; overall verdict aggregates comparable
  endpoints (`improved`/`regressed`/`mixed`/`unchanged`/`inconclusive`).
- Service/environment/Python/platform/sampling-rate mismatches, truncation
  and small samples are surfaced as warnings/notes; evidence strings record
  before→after values and percentage deltas.

### CLI and storage (`cli/commands/runtime.py`, `storage/sqlite_store.py`)

- `traceimpact runtime analyze` accepts a capture file or `stored:LABEL` /
  `--stored LABEL`, optional `--save-label`, threshold overrides,
  `terminal|json` output and `-o FILE`; `traceimpact runtime compare` accepts two
  capture references with `--min-requests`, `--format`, `-o` and
  `--fail-on-regression` (exit `10` on overall `regressed`/`mixed`).
- `SQLiteStore` adds `save_runtime_capture`, `get_runtime_capture`,
  `get_runtime_capture_by_label`, `get_runtime_analysis`,
  `list_runtime_captures`, `delete_runtime_capture` and `runtime_stats()`.
  Reading a stored reference re-runs analysis with the CLI/config thresholds
  on the stored capture content (a new analysis `id`/`created_at` is generated
  each invocation; content is otherwise equal).
- Security/privacy guidance is in [security.md](security.md).

## Extension points

- **New database adapter** — implement `DatabaseAdapter`, add a plan parser to
  `PlanIR`, register in `adapters/__init__.py`. All analysis operates on
  `PlanIR` and the shared models.
- **New diagnostic rule** — add a check in `analysis/diagnostics.py` returning
  `DiagnosticFinding`.
- **New index heuristic** — extend `analysis/index_advisor.py`; coverage and
  prefix dedupe apply automatically.
- **New report format** — add a renderer/template in `reporting/`.
- **New source language for code attribution** — extend
  `code_attribution/extractor.py`; the mapper and qid/fingerprint matching are
  language-agnostic.
- **New CI provider** — implement the provider interface in `traceimpact/ci/`
  and resolve it from `ci.provider`; `check` does not need provider-specific
  code.
- **New fix candidate kind** — extend `impact/candidates.py` and the
  verification engine if the fix needs special safety rules.
- **New runtime integration** — add a helper in `runtime/integrations.py` that
  calls the recorder inside try/except-safe hooks; keep privacy rules in
  `runtime/recorder.py` (never pass raw params/errors to storage). Endpoint
  attribution is observed-only by design.
- **Team metadata store** — `SQLiteStore` is the only storage implementation;
  a PostgreSQL-backed store can mirror its interface for shared baselines and
  impact history.
