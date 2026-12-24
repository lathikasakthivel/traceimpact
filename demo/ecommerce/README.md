# PlanGuard e-commerce demo (Stage 4)

A deterministic, realistic PostgreSQL e-commerce workload for exercising the
PlanGuard workflow end to end on one server:

- `customers`, `products`, `orders`, `order_items`, `payments`, `inventory`
- foreign keys, unique checks, composite indexes, a GIN trigram index
- raw SQL in `repository.py` **and** tagged SQLAlchemy ORM query-builder chains
- deliberate inefficiencies: missing composite indexes, join keys without
  indexes, leading-wildcard search, deep `OFFSET` pagination and an N+1 ORM
  pattern
- a performance-impacting migration (`002_regression.sql`) and its corrected
  migration (`003_fix.sql`)

All benchmark/gate/check/verify commands use PlanGuard's isolated `scratch`
databases created on the server in `PLANGUARD_DATABASE_URL`. Your own
databases are not modified. Optional `scripts/setup_demo_db.py` is only for
interactive inspection or live-drift demonstrations and creates a dedicated
`planguard_ecommerce_demo` database.

## Files

| Path | Purpose |
|---|---|
| `migrations/001_schema.sql` | Base schema with FKs/checks and deliberately missing indexes |
| `migrations/002_regression.sql` | Drops the `orders` composite indexes and replaces them with narrow single-column indexes |
| `migrations/003_fix.sql` | Restores the composites, drops the narrow indexes and adds the missing join/reconciliation/low-stock/trigram indexes |
| `seed.py` | Deterministic dataset generator (`PLANGUARD_DATABASE_URL` / `PLANGUARD_DATASET_SIZE` when called by PlanGuard) |
| `queries.sql` | 7 benchmark queries with parameter sweeps (12 measured variants) |
| `models.py` | SQLAlchemy models (SQLAlchemy optional; static extraction does not import it) |
| `repository.py` | Raw SQL repository + ORM repository with qid tags, inefficiencies and an N+1 loop |
| `planguard.yml` | Healthy/fixed config: migrations 001-003, `scratch` isolation, `standard` profile (40 iterations / 8 warmup) |
| `planguard-regression.yml` | Regression config: migrations 001-002 (`003_fix.sql` excluded), gates on `warning` |
| `scripts/setup_demo_db.py` | Optional helper to create/seed a standalone demo database (`planguard_*` only) |

`requirements.txt` lists `psycopg2-binary` (already a PlanGuard dependency) and
SQLAlchemy (optional, for executing the ORM repository).

## Prerequisites

- Python 3.10+ and PlanGuard installed from this repository (`pip install -e .`).
- PostgreSQL 13+ (validated locally on PostgreSQL 16.11) reachable with a role
  that can create databases (`CREATEDB`), because benchmarks use `scratch`
  isolation.
- `pg_trgm` available (created by `001_schema.sql`; it ships with standard
  PostgreSQL contrib packages).
- Optional: HypoPG for hypothetical-index verification; not required here.

Set the maintenance DSN (any database on the server is fine; it is not
mutated):

```bash
# Linux/macOS
export PLANGUARD_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres

# Windows PowerShell
$env:PLANGUARD_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/postgres"
```

Run the commands below from `demo/ecommerce/`.

## Deterministic setup and discovery

```bash
planguard doctor --config planguard.yml
planguard scan --dir . --check-db
```

`scan` is read-only. It discovers `queries.sql` (7 queries), 21 embedded SQL
statements across the demo (including 14 raw SQL + ORM builder sites in
`repository.py`, plus seed/setup SQL), the three migrations and `seed.py`. `repository.py` includes an ORM N+1 loop
(`ORMRepository.customer_orders_n_plus_one`); PlanGuard statically extracts the
outer and inner ORM statements, but this version does **not** automatically
count loop iterations or benchmark the N+1 execution itself.

The seed is deterministic (`random.Random(20241223)` / fixed names/prices):
default `4000` orders produces 125 customers, 125 products, ~9.8k order items,
4000 payments and 250 inventory rows. Set `PLANGUARD_DATASET_SIZE` or pass
`--orders N` to `seed.py` to change the size; PlanGuard passes
`benchmarks.dataset_sizes` through as `PLANGUARD_DATASET_SIZE` when configured.

Optional standalone database for manual inspection:

```bash
python scripts/setup_demo_db.py --recreate --orders 1000
# prints DEMO_DATABASE_URL=postgresql://.../planguard_ecommerce_demo
python repository.py    # smoke-run the raw repository against PLANGUARD_DATABASE_URL
```

## 1. Capture a baseline on the healthy schema

```bash
planguard benchmark --config planguard.yml --label main
```

This creates a throw-away scratch database, applies migrations 001-003, runs
`seed.py`, measures all 12 query variants, and saves baselines under `main`.
The terminal report includes p50/p95/p99 latency, buffers, plan diagnostics
and SQL anti-pattern diagnostics (missing composite indexes, leading-wildcard
`LIKE`, deep `OFFSET`, full scan warnings, ...).

Use `--profile quick` for a faster, noisier smoke run, or `--profile thorough`
for more samples; explicit CLI flags win over the config profile.

## 2. Healthy check / CI feedback

```bash
planguard check --config planguard.yml --baseline main --all-queries --no-publish
```

`--all-queries` benchmarks the full workload even though there are unrelated
git changes in the checkout; without it, `check` benchmarks only queries
affected by the detected change set (and may report that no benchmark was
needed). On the fixed schema the local run passes with exit code `0` and writes
`reports/planguard-report.{html,json,md}`.

The healthy config deliberately relaxes `thresholds.latency_pct` to `50` and
gates on `critical` so sub-millisecond laptop jitter does not fail the demo;
the regression config uses `latency_pct: 20` and gates on `warning`.
`planguard gate --config planguard.yml --baseline main` exercises the same
comparison/report path. Real CI publishing is opt-in: without a token /
`--publish` and without GitHub/GitLab CI context, `check` runs in local report
mode. On GitHub/GitLab with tokens it publishes a check/commit status and one
idempotent PR/MR summary.

## 3. Deliberate regression migration

`planguard-regression.yml` excludes `003_fix.sql`, so only 001-002 run:
`orders(customer_id, placed_at DESC)` and `orders(status, placed_at DESC)` are
replaced by narrow indexes `orders(customer_id)` and `orders(status)`.

```bash
planguard gate --config planguard-regression.yml --baseline main
```

Expected on a local PostgreSQL instance: exit code `10` with regression
findings (latency and/or plan/index changes) for affected queries, and report
files `reports/regression-report.{html,json,md}`. Exact timings and which
queries cross the threshold vary with hardware; the plan/index changes and
missing indexes are deterministic.

## 4. Migration impact and fix candidates

```bash
planguard impact analyze --config planguard-regression.yml \
  --migration migrations/002_regression.sql --no-code
planguard impact list
planguard impact candidates latest
```

The analysis reports the dropped/added indexes with source line references
(`migrations/002_regression.sql`), DDL lock/rewrite risks, affected queries
with reasons and source references from `queries.sql`, and candidate fixes
(`restore_index`, `create_index`, `analyze`). Candidates are hypotheses; none
are applied to any database.

Use `--no-code` to skip source scanning, or omit it to include code attribution
from `repository.py` in the affected-query evidence. `planguard code extract
--config planguard.yml --json` shows raw and ORM extraction; `planguard code
map --config planguard.yml --json` maps every benchmark query to
`repository.py` (7/7 queries map by qid in the local check, including ORM
locations for `order_history`, `recent_orders_by_status`, `order_detail` and
`product_search`).

## 5. Compose candidates and verify fixes in isolation

```bash
# Copy the restore_index candidate ids from `planguard impact candidates latest --json`
planguard impact compose <restore-id-1> <restore-id-2>
planguard verify --config planguard-regression.yml \
  --candidate <restore-id-1> --candidate <restore-id-2> \
  --iterations 10 --warmup 3 --no-lock-probe
```

Or verify the corrected migration directly:

```bash
planguard verify --config planguard-regression.yml \
  --file migrations/003_fix.sql \
  --iterations 10 --warmup 3 --no-lock-probe
```

`verify` prepares an isolated scratch database from the regression config
(001-002 + seed), measures affected queries before the fix, applies the fix,
measures again, compares both states against the `main` baseline, and records
the verdict (`resolved`, `partially_resolved`, `not_resolved`, `worse`,
`inconclusive`), storage estimates/measurements, lock risks and trade-offs.
`--no-lock-probe` skips the empirical DDL lock-contention probe; omit it on a
quiet local server to include the probe. Pass `--write-sql "INSERT INTO orders
(customer_id, status, total, placed_at, shipping_name) VALUES (1, 'paid', 10.0,
now(), 'Demo')"` to measure write overhead empirically, and `--concurrency 4`
to include a concurrent load probe. Composed candidates with incompatible
index SQL are refused with exit code `10`.

## 6. Schema drift demonstration

Healthy migrations replayed in isolation:

```bash
planguard drift --config planguard.yml --replay --no-fail
```

Expected: `in sync`, exit code `0`.

To see drift detection, create a standalone database using the regressed
migration set (001-002 only) and compare it with the healthy migrations
(001-003):

```bash
python scripts/setup_demo_db.py --recreate --exclude-fix --orders 1000
# Use the printed DEMO_DATABASE_URL:
planguard drift --config planguard.yml --db <DEMO_DATABASE_URL>
```

Expected on the local run: exit code `10` with 9 differences — 7
`missing_in_live` indexes from `003_fix.sql` and 2 `extra_in_live` narrow
indexes from `002_regression.sql`. `drift` only reads catalog metadata; the
standalone database is not modified. Re-running `setup_demo_db.py --recreate`
without `--exclude-fix` brings it to the healthy schema.

## 7. Reports and metadata

All state lives in `demo/ecommerce/.planguard/planguard.db` (SQLite) and
reports under `demo/ecommerce/reports/` (both gitignored). Useful commands:

```bash
planguard baseline list --label main
planguard report --config planguard.yml --comparison latest --format markdown -o reports/latest.md
planguard index recommend --config planguard-regression.yml --no-hypopg
```

`index recommend` runs against an isolated database prepared from the config
and lists missing indexes with storage/write-cost context. `--no-hypopg` avoids
requiring the HypoPG extension.

Delete `.planguard/` and `reports/` to reset the demo.

## What was actually verified locally

On Windows 11, Python 3.13.1, PostgreSQL 16.11 (throwaway local cluster):

- `doctor` and read-only `scan` succeeded; `scan` found 7 queries, 21 embedded
  SQL statements, 3 migrations and `seed.py`.
- `benchmark --label main` ran in scratch isolation and saved 12 baselines.
- `check --all-queries --no-publish` passed (exit `0`) on the healthy schema
  after the threshold adjustment (40-sample run; reports written).
- `gate --config planguard-regression.yml --baseline main` failed with exit
  `10` and regression findings on the regressed schema.
- `impact analyze` produced schema changes, lock risks, affected queries and
  fix candidates; `impact compose` composed the two restored indexes as
  compatible.
- `verify --file migrations/003_fix.sql` ran in scratch isolation and exited
  `0`; storage and lock-risk trade-offs were reported.
- `drift --replay` was in sync; `drift --db <regressed standalone db>` detected
  9 differences and exited `10`.
- `code map` mapped 7/7 queries to `repository.py` (raw and ORM locations);
  static ORM extraction reconstructed representative SQL for the SQLAlchemy
  chains. Exact timings are hardware-dependent and are not asserted here.

Not verified in this demo: Docker isolation (daemon unavailable locally),
HypoPG verification (extension not installed), live GitHub/GitLab publishing
(no tokens/CI runner), and automatic N+1 detection (not implemented in 0.4.0).
