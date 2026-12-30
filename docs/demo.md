# Demo: e-commerce regression walkthrough

> **Stage 4 demo:** a second, larger deterministic e-commerce workload with
> raw SQL and SQLAlchemy ORM queries, advanced migration/history modeling,
> schema drift, composition and verification lives in
> [`demo/ecommerce/`](../demo/ecommerce/README.md). The guide below covers the
> original Stage 2/3 demo in `demo/`.

The `demo/` directory contains a small e-commerce schema, a deterministic seed
generator, a repository layer (`app.py`) and two TraceImpact configurations:

| File | Purpose |
|---|---|
| `demo/migrations/001_initial.sql` | Base schema (`customers`, `products`, `orders`, `order_items`) with **deliberately missing indexes**: no index on `orders(customer_id, created_at)`, no indexes on `order_items(order_id)` / `order_items(product_id)`, no trigram index on `products(name)`. Ships `idx_orders_status_created_at (status, created_at DESC)`, `idx_orders_created_at`, `idx_products_category`. |
| `demo/migrations/002_regression.sql` | Simulates a risky PR: drops `idx_orders_status_created_at` and replaces it with a narrow `idx_orders_status (status)`. |
| `demo/migrations/003_fix.sql` | The fix: restores `idx_orders_status_created_at`, drops `idx_orders_status`, adds the missing indexes (`orders(customer_id, created_at DESC)`, `order_items(order_id)`, `order_items(product_id)`, GIN trigram `products(name)`), then `ANALYZE`. |
| `demo/seed.py` | Deterministic dataset generator (default 20,000 orders; `TRACEIMPACT_DATASET_SIZE` overrides). |
| `demo/queries.sql` | Six benchmark queries, two with parameter sweeps — 10 measured variants in total. |
| `demo/app.py` | Runnable repository layer with the same six queries, tagged with `/* traceimpact:qid=<id> */`, used by `traceimpact code map`. |
| `demo/traceimpact.yml` | Healthy configuration: all migrations (001–003), 40 iterations / 8 warmup, `isolation.mode: scratch`, gates on `critical`. |
| `demo/traceimpact-regression.yml` | Regression configuration: same, but `migrations_exclude: ["003_fix.sql"]` and gates on `warning`. |

The generated `.traceimpact/` metadata store and `reports/` directory are
gitignored.

---

## Prerequisites

- PostgreSQL 13+ (16 recommended) reachable with a role that has `CREATEDB`,
  because the demo uses `scratch` isolation. Point `TRACEIMPACT_DATABASE_URL` at a
  maintenance database such as `postgres`:

  ```bash
  export TRACEIMPACT_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
  ```

  With Docker you can start a disposable server instead:

  ```bash
  docker run -d --name traceimpact-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
  export TRACEIMPACT_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
  ```

- TraceImpact installed from this checkout (`pip install -e .`). See the
  [README](../README.md#installation).
- Optional: `pg_trgm` (created by `001_initial.sql`) and `hypopg` for
  hypothetical-index verification. `pg_trgm` ships with PostgreSQL
  contrib packages; `hypopg` is not required (the demo passes `--no-hypopg`
  where noted).

Each benchmark run creates a throw-away `traceimpact_<random>` database on that
server, applies migrations 001–003 (or 001–002 for the regression config), runs
`seed.py` against it with the dataset size, benchmarks, and drops it. Your own
databases are untouched.

---

## Walkthrough

Run everything from `demo/`.

### 1. Check the environment

```bash
cd demo
traceimpact doctor
```

`doctor` checks the config, database connectivity, optional extensions
(`pg_stat_statements`, `hypopg`), Docker, git and the metadata store. Optional
checks report `WARN` without failing.

### 2. Capture a baseline on the healthy schema

```bash
traceimpact benchmark --label main --format md -o reports/baseline.md
```

This benchmarks 10 query variants (6 queries; `order_history` has 3 parameter
sets and `orders_by_status` and `customer_order_summary` have 2 each, so they
expand to `#1`, `#2`, `#3`) and binds the resulting baselines to the label
`main`. The terminal report shows per-query latency and buffer statistics plus
plan/SQL diagnostics.

The seed runs once per isolated database, so the first run takes a little
longer (a few seconds for 20,000 orders); the benchmark itself is quick.

### 3. Pass the gate on the healthy schema

```bash
traceimpact gate --baseline main
```

Expected: **verdict PASS, exit code 0**. It benchmarks the same healthy schema
again, compares against `main`, writes `reports/traceimpact-report.{html,json,md}`
(per `ci.report`, `ci.json_report`, `ci.markdown_report`) and exits `0`.

You may see `WARN` findings or `noise` classifications on sub-millisecond
queries: on a laptop, p95 swings of 20–30% are often just scheduling jitter.
That is why the healthy demo config sets `gate_fail_on: critical` (and
`ci.fail_on: critical`) — only large latency/buffer deltas or plan changes fail
the gate. The comments in `demo/traceimpact.yml` explain this. Use a quiet
machine or more iterations if you want tighter numbers.

### 4. Simulate the regressing pull request

`demo/traceimpact-regression.yml` excludes `003_fix.sql`, so the isolated
database only gets migrations 001–002: the composite `(status, created_at)`
index is replaced by a narrow `status`-only index and the four indexes from
the fix migration are absent.

```bash
traceimpact gate --config traceimpact-regression.yml --baseline main
```

Expected: **verdict FAIL, exit code 10**. Compared with the `main` baseline,
the five `order_history` and `customer_order_summary` variants consistently
regress:

- `order_history #1/#2/#3` lose the composite
  `(customer_id, created_at)` index and switch to a worse plan (index change,
  bitmap heap scan → sequential scan), with large latency increases,
- `customer_order_summary #1/#2` lose the join indexes on `order_items` and
  slow down sharply (scan-strategy changes → critical).

`orders_by_status #1/#2` also lost the composite `(status, created_at)` index
in favour of the narrow `status`-only index; depending on the planner's choice
and timing they may be flagged as well (when they fall back to a sequential
scan + sort), so a run typically reports 5–7 critical regressions. The five
above are the stable ones.

The regression config writes `reports/regression-report.{html,json,md}` and
gates on `warning`. Its `ci.report` paths differ from the healthy config so
the two reports do not overwrite each other.

To capture the console output as JSON (useful for CI):

```bash
traceimpact gate --config traceimpact-regression.yml --baseline main --format json
```

The exit code is still `10`; the report files are still written.

### 5. Let TraceImpact recommend the missing indexes

```bash
traceimpact index recommend --config traceimpact-regression.yml --no-hypopg
```

`index recommend` prepares an isolated database from the config's migrations
and seed, captures plans for the configured queries, introspects the existing
indexes in that isolated database and produces recommendations. With the
regression schema it should identify five missing indexes:

| Table | Columns | Method | Addresses |
|---|---|---|---|
| `orders` | `(customer_id, created_at)` | btree | `order_history` |
| `orders` | `(status, created_at)` | btree | `orders_by_status` (replaces the narrow status-only index) |
| `order_items` | `(product_id)` | btree | `customer_order_summary` / `top_products` joins |
| `order_items` | `(order_id)` | btree | `customer_order_summary` join |
| `products` | `(name)` | gin (`gin_trgm_ops`) | `product_search` leading-wildcard `ILIKE` |

With the healthy config (`traceimpact index recommend` without
`--config traceimpact-regression.yml`) the fix migration's indexes are present,
so TraceImpact reports **0 recommendations** and lists the 12 existing indexes.
Redundancy detection only compares indexes with the same method (and skips
primary/unique constraints and partial indexes), so the btree
`products(category)` index is not treated as redundant with the GIN trigram
index on `products(name)`.

Add `--format json -o reports/index-recommendations.json` for machine-readable
output. Without `--no-hypopg`, candidates are verified with HypoPG when the
extension is installed in the isolated database (the migration would need
`CREATE EXTENSION hypopg`, or use `--no-hypopg` as above); otherwise the
recommendations are heuristic only.

### 6. Test a candidate index (read benefit vs. write cost)

```bash
traceimpact index test --config traceimpact-regression.yml --index 1 --iterations 15
```

`index test` creates the candidate index in a throw-away database, measures the
related queries before and after, estimates storage from live relation stats,
applies a heuristic write-overhead estimate, and records trade-off notes. In
`isolation.mode: none` the command refuses to touch the target unless
`--allow-external` is passed, and drops the index afterwards.

To measure write overhead empirically, pass a self-contained DML statement
(no `:name` placeholders):

```bash
traceimpact index test --config traceimpact-regression.yml --index 1 \
  --query-id "order_history#2" \
  --write-sql "INSERT INTO orders (customer_id, status, total) VALUES (1, 'paid', 10.0)" \
  --write-iterations 5
```

### 7. Link benchmark queries to application code

```bash
traceimpact code map
```

`code map` extracts SQL from `app.py` (Python AST, no database needed) and
matches it to the benchmark queries by `/* traceimpact:qid=<id> */` tag first,
then by SQL fingerprint. All six demo queries map to `app.py`:

```bash
traceimpact code map --json
```

Try `traceimpact code extract --json` to see every SQL-bearing call site that was
found, including file, line, enclosing function/class, kind and fingerprint.

### 8. Workload profiling (optional)

If `pg_stat_statements` is available and preloaded, you can capture traffic
from a real database and replay it:

```bash
traceimpact workload profile --limit 30 -o workload.json
traceimpact workload replay workload.json --concurrency 4 --iterations 1
```

`workload profile` reads `pg_stat_statements`; `workload replay` prepares an
isolated database from the config's migrations and seed, filters out
bind-parameter, session-control and DDL statements, and executes the rest
through the rollback-only measurement path with worker threads. Replay against
the regression schema is a quick way to see how real traffic would behave
without the fix.

### 9. Inspect stored runs, comparisons and reports

```bash
traceimpact baseline list --label main
traceimpact report --comparison latest --format markdown -o reports/latest.md
```

The metadata store at `demo/.traceimpact/traceimpact.db` holds baselines, label
bindings, runs, comparisons, reports and (for impact/verification commands)
impact records, fix candidates and verification results. Delete it (or the whole
`demo/.traceimpact/` directory) to start over.

### 10. Discover the project

```bash
traceimpact scan --dir demo
```

`scan` is read-only: it reports the detected project type (`raw-sql` for the
demo), `queries.sql` (6 queries), the embedded SQL calls in `app.py`,
the three migrations with their parsed schema changes, and the seed script. It
never executes application code and masks database credentials.

`traceimpact init` uses the same discovery to generate a tailored `traceimpact.yml`
and query file in a new project. In a project with embedded SQL and no query
files it exports the discovered SQL to `queries/discovered.sql` (or falls back
to `queries/example.sql` with `--example`).

### 11. Analyse migration impact

```bash
traceimpact impact analyze --config traceimpact-regression.yml \
  --migration migrations/002_regression.sql --no-code
traceimpact impact list
traceimpact impact candidates latest
```

`002_regression.sql` drops `idx_orders_status_created_at (status, created_at)`
and adds the narrow `idx_orders_status (status)`. The impact record (persisted
in the metadata store) reports both schema changes with the table and columns
recovered from the migration catalog, four affected queries with reasons and
priority, and fix candidates:

- `restore_index` — recreate the dropped composite index (with its original
  definition);
- `create_index` — missing indexes identified by the index advisor;
- `analyze` — refresh planner statistics.

Candidates are hypotheses; nothing is applied to your database. `impact show
<id>` (or `impact show latest`) prints the evidence, and `impact candidates
latest --json` is machine-readable.

### 12. Verify a fix candidate

```bash
traceimpact verify --config traceimpact-regression.yml \
  --candidate <restore-index-candidate-id>
```

`verify` prepares an isolated scratch database from the configured migrations
and seed, measures the affected queries in the regressed state, applies the
candidate fix there, measures again, compares both states against the stored
`main` baseline and records the verdict plus write/storage/lock/throughput
trade-offs: static DDL lock-mode/rewrite risks, an empirical isolated lock
probe (disable with `--no-lock-probe`), and concurrency latency/throughput
when `--concurrency` is used. The candidate status in the store is updated
(`verified_resolved`, `verified_partially_resolved`, …). Passing
`--candidate <id>` more than once composes the candidates and verifies the
combined fix; `impact compose` previews the combined plan and compatibility.

You can also verify a SQL file directly. The demo fix migration restores the
composite index, drops the narrow one and adds the missing indexes:

```bash
traceimpact verify --config traceimpact-regression.yml \
  --file migrations/003_fix.sql --format json
```

On the demo with local PostgreSQL 16.11, `003_fix.sql` resolves the
`order_history` variants but leaves residual regressions on `orders_by_status`
and `customer_order_summary`; the verdict is `partially_resolved` and the
command exits `10`. Storage estimates/measurements and write/concurrency
notes are included in the result. Pass `--write-sql "INSERT ..."` to measure
index write overhead and `--concurrency 4` to run a concurrent load probe.

In `isolation.mode: none`, `verify` refuses to touch the target unless
`--allow-external` is passed, and even then accepts only reversible
`CREATE INDEX` / `ANALYZE` fixes, dropping indexes it created afterwards.

### 13. Run the PR-aware check

`traceimpact check` benchmarks only queries affected by the detected change set
and compares them with the baseline. With no `--publish` and no GitHub token it
runs in local mode and prints the summary:

```bash
traceimpact check --config traceimpact-regression.yml --no-publish --format json
traceimpact check --config traceimpact-regression.yml --all-queries --no-publish
```

On a clean checkout `check` falls back to the full workload; `--all-queries`
forces that mode explicitly. Against the regression config, the full-workload
check reports the regressions (`order_history`, `orders_by_status`,
`customer_order_summary`, plus warnings/improvements for the others), writes
HTML/JSON/Markdown reports, prints the Markdown summary and exits `10`. With a
GitHub token and the `checks: write` / `pull-requests: write` permissions it
also creates/updates a Check run and one idempotent PR comment; on GitLab CI
with `TRACEIMPACT_GITLAB_TOKEN` it posts a commit status and updates one MR note.

### 14. Compose fixes and inspect schema drift

```bash
traceimpact impact candidates latest --json
traceimpact impact compose <restore-index-id> <create-index-id>
traceimpact verify --config traceimpact-regression.yml \
  --candidate <restore-index-id> --candidate <create-index-id>
traceimpact drift --config traceimpact-regression.yml --replay --no-fail \
  --format json -o reports/drift.json
```

`impact compose` checks whether the candidate fixes can be applied together,
flags redundant members/interactions and prints the combined SQL (incompatible
compositions exit `10`). `verify` with repeated `--candidate` verifies that
combined fix.

`drift` compares the migration-defined schema with a live database. On the
demo's healthy migrations against a database that has the healthy schema it
reports in sync (`0`); after `002_regression.sql` has been applied the live
schema differs from the migrations directory and it exits `10` unless
`--no-fail` is passed. With `--replay`, migrations are applied to a throw-away
scratch database and that schema is introspected instead of the target, so the
target is never touched. `--schema` selects schemas; `--migration` selects
explicit migration files.

---

## What the demo shows

- **Isolation:** every benchmark builds a throw-away database from migrations
  and seed; the maintenance database is never modified.
- **Parameter sensitivity:** `order_history` is measured for three customer
  ids; the regression hits all three differently (index scan vs. bitmap heap
  scan vs. sequential scan).
- **Plan-level causality:** dropping one composite index changes scan
  strategies and row estimates; the report names the relation, the operator
  and the index that changed.
- **Statistical evidence:** every regression finding carries p-values
  (Welch / Mann-Whitney), Cohen's d and a 0–100 score, so small jitter is
  classified as `noise`/`unchanged` rather than a regression.
- **Index advice:** the advisor proposes the exact indexes that the fix
  migration adds, with storage and write-cost context.
- **Code attribution:** the qid tags connect benchmark queries to `app.py`.
- **Discovery:** `scan` finds the SQL workload, migrations, seed and framework
  without executing project code or modifying a database.
- **Impact attribution:** dropping the composite index is traced to the
  affected queries, their source references and the schema objects involved;
  fix candidates are generated from the migration catalog and index advisor.
- **Counterfactual verification:** `verify` measures before/after in isolation
  and reports whether the fix resolved or introduced regressions, plus
  write/storage/lock/throughput trade-offs; multiple candidates can be composed
  and verified together.
- **Schema drift:** `drift` compares migrations with a live database (or an
  isolated migration replay) and reports missing/extra objects and type
  changes.
- **PR check:** `check` selects affected queries, compares with the baseline
  and produces a summary suitable for a GitHub Check run/PR comment or a GitLab
  commit status/MR note.
- **CI contract:** the healthy gate exits `0`; the regression gate exits `10`.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Isolation error` / `permission denied to create database` | The role lacks `CREATEDB`. Use a superuser, or set `isolation.mode: docker` (Docker running) or `none` with `--no-isolation`. |
| `Isolation error` mentioning Docker | Docker daemon is not running. Start Docker Desktop / the daemon, or use `scratch`. |
| Gate exits `0` on the healthy schema but shows `WARN` findings | Expected on jittery laptops with sub-millisecond queries; the healthy config gates on `critical`. |
| Regression gate exits `0` | You probably ran it without `--config traceimpact-regression.yml`, or the baseline `main` was captured with the regression schema (it must be captured with the healthy config first). Delete `demo/.traceimpact/` and redo steps 2–4. |
| `pg_trgm` extension missing | Install PostgreSQL contrib (`postgresql-contrib`) on the server, or remove the GIN recommendation path; `001_initial.sql` needs it. |
| `index recommend` returns no recommendations on the regression config | Ensure you pass `--config traceimpact-regression.yml` and run from `demo/` (or pass `--queries`). |
| `verify` exits `10` with `partially_resolved` | The fix did not resolve every regression against the stored baseline. Inspect the per-query before/after evidence in the JSON output; the demo's `003_fix.sql` intentionally leaves residual regressions. |
| `check` selects all queries instead of changed queries | The base ref is missing locally (shallow clone) or the working tree is clean. Fetch the base branch (`fetch-depth: 0` in CI) or pass `--base`; use `--all-queries` deliberately for a full check. |
| `init` generated `queries/example.sql` instead of discovered SQL | No SQL files or embedded SQL were found; use `--write-queries`/`scan` to inspect what was discovered, or add query files and re-run `init --force`. |

---

## Running the demo in CI

`.github/workflows/ci.yml` runs the same walkthrough against a `postgres:16`
service container on every push and pull request (see
[ci-cd.md](ci-cd.md#demo-workflow-in-this-repository)).
