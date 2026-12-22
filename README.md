# PlanGuard

**Open-source, local-first PostgreSQL performance engineering platform.**
PlanGuard captures execution plans, benchmarks queries in isolated databases,
detects performance regressions with statistical evidence, explains *why* they
happened, recommends and tests indexes, and turns all of it into a CI/CD gate.

Everything runs on your machine. There is no mandatory SaaS, no upload, and
the only metadata store is a SQLite file in your project (`.planguard/planguard.db`).

> **Project status:** `0.1.0` (alpha). Implementation and internal validation
> are complete. Final end-to-end acceptance testing and production-readiness
> sign-off are pending; see [docs/project-status.md](docs/project-status.md).

---

## Why PlanGuard?

Query performance regressions usually reach production silently: a migration
drops an index, a query changes shape, a parameter value triggers a different
plan, and nobody notices until p95 latency doubles. `EXPLAIN` output is
transient, benchmark scripts are ad hoc, and CI pipelines rarely know what the
queries used to cost.

PlanGuard closes that loop:

| Stage | What PlanGuard does |
|---|---|
| **Capture** | Normalises PostgreSQL `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` output into a database-agnostic **PlanIR** tree. |
| **Benchmark** | Runs queries with warmup, repeated timed iterations, optional concurrency and dataset scaling, in a scratch database, an ephemeral Docker container, or an external database. |
| **Diagnose** | Plan rules (seq scans, nested loops, row-estimate errors, disk spills, repeated scans, buffer reads) plus SQL anti-pattern analysis (leading-wildcard `LIKE`, functions on columns, deep `OFFSET`, …). |
| **Version** | Stores content-addressed baselines with labels (`main`, `release-1.4`, …), exportable/importable as JSON. |
| **Compare** | Combines latency delta, buffer reads, plan-structure changes and estimate errors into a 0–100 regression score, backed by Welch's t-test, Mann-Whitney U and Cohen's d. |
| **Explain** | Layered causality: plan-level → operator-level → statistical → code/commit attribution. |
| **Optimise** | Index advisor with composite/GIN/join-key heuristics, HypoPG verification when installed, redundancy detection, and isolated `index test` for read benefit vs. write overhead. |
| **Gate** | `planguard gate` runs the benchmark, compares against a baseline, writes HTML/JSON/Markdown reports and exits with a stable code for CI. |
| **Attribute** | Extracts SQL from Python source (raw SQL and common Django ORM patterns) and maps it to benchmark queries by `planguard:qid` tag or SQL fingerprint. |
| **Workload** | Profiles real traffic from `pg_stat_statements` and replays it with concurrency. |

---

## Requirements

- Python **3.10+**
- PostgreSQL **13+** (tested against PostgreSQL 16)
- Optional: Docker (for `isolation.mode: docker`), [HypoPG](https://github.com/HypoPG/hypopg) (hypothetical-index verification), `pg_stat_statements` (workload profiling)

---

## Installation

PlanGuard is not yet published to PyPI. Install from a source checkout:

```bash
git clone <your-plan-guard-checkout> planguard
cd planguard
python -m pip install -e .            # core CLI + library
python -m pip install -e ".[api]"     # + optional local REST API (FastAPI/uvicorn)
python -m pip install -e ".[dev]"     # + pytest / coverage / pyflakes
```

Verify the install:

```bash
planguard --version
planguard doctor
```

`planguard` is a normal Python package (`src/planguard/`) and can also be used
as a library (`from planguard.analysis.regression import compare_run`).

---

## Quick start

```bash
# 1. Create a configuration and an example query file in your project
cd my-project
planguard init --database-url postgresql://user:pass@localhost:5432/mydb

# 2. Point PlanGuard at your database (or pass --db / set database.url)
export PLANGUARD_DATABASE_URL=postgresql://user:pass@localhost:5432/mydb

# 3. Describe migrations, seed data and queries in planguard.yml
#    (see docs/configuration.md), then capture a baseline:
planguard benchmark --label main

# 4. Check connectivity, extensions and tooling
planguard doctor

# 5. Later: benchmark the current state and compare against the baseline
planguard gate --baseline main
```

`planguard benchmark` runs inside an isolated database by default: with
`isolation.mode: scratch` (default) it creates a throw-away database on the same
server, applies `migrations_dir`, runs `seed_script`/`seed_sql`, benchmarks, and
drops it afterwards. PlanGuard **never** mutates a non-isolated target database
unless you explicitly opt in (`isolation.mode: none` plus
`benchmarks.setup_target: true`).

For a complete runnable example with an intentionally bad query workload, a
simulated regression migration and a fix, see the [demo](docs/demo.md):

```bash
cd demo
export PLANGUARD_DATABASE_URL=postgresql://postgres@localhost:5432/postgres
planguard benchmark --label main                 # healthy schema (migrations 001-003)
planguard gate --baseline main                   # passes
planguard gate --config planguard-regression.yml --baseline main   # fails, exit code 10
planguard index recommend --config planguard-regression.yml
planguard code map
```

---

## CLI at a glance

| Command | Purpose |
|---|---|
| `planguard init` | Create `planguard.yml`, `.planguard/` and an example query file. |
| `planguard analyze` | Capture plans, measure queries, diagnose plans + SQL patterns; optional `--index`. |
| `planguard benchmark` | Benchmark queries and store the run + baselines (`--label main`). |
| `planguard compare` | Benchmark (or load `--run`) and compare against a baseline. |
| `planguard gate` | CI gate: benchmark → compare → write reports → exit non-zero on regression. |
| `planguard report` | Render HTML/JSON/Markdown/terminal reports from stored runs/comparisons. |
| `planguard baseline list\|save\|show\|delete\|export\|import` | Manage labelled, content-addressed baselines. |
| `planguard index recommend` | Missing-index recommendations, redundancy detection, optional HypoPG verification. |
| `planguard index test` | Measure a candidate index's read benefit and write overhead in isolation. |
| `planguard workload profile\|replay` | Capture `pg_stat_statements` traffic and replay it with concurrency. |
| `planguard code extract\|map` | Extract SQL from application code and map benchmark queries to it. |
| `planguard doctor` | Check config, database, extensions, Docker, git and metadata store. |
| `planguard serve` | Start the optional local REST API (`pip install -e ".[api]"`). |
| `planguard version` | Print the version. |

Every command supports `--config PATH` (a per-command option). Full reference
with options and examples: [docs/cli.md](docs/cli.md).

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Success |
| `1` | Generic PlanGuard error |
| `2` | Configuration error |
| `3` | Database connection error |
| `4` | Database adapter error |
| `5` | SQL or plan parse error |
| `6` | Benchmark error |
| `7` | Isolation error (scratch DB / Docker) |
| `8` | Metadata store error |
| `10` | **Performance gate failed** (`RegressionDetected`) |
| `130` | Interrupted |

---

## Configuration in 30 seconds

```yaml
project: my-app

database:
  url: ${PLANGUARD_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
  adapter: postgres
  statement_timeout_ms: 120000

metadata:
  store: sqlite
  path: .planguard/planguard.db

benchmarks:
  iterations: 20
  warmup: 3
  concurrency: 1
  queries:
    - queries/**/*.sql
  migrations_dir: migrations/
  seed_script: scripts/seed.py
  dataset_sizes: []

thresholds:
  latency_pct: 20
  buffer_read_pct: 50
  p_value: 0.05
  min_effect: 0.3
  scan_change: critical
  join_change: warning
  gate_fail_on: warning

isolation:
  mode: scratch        # scratch | docker | none
  database: postgres
  keep: false

ci:
  baseline: main
  # fail_on: warning    # optional override for thresholds.gate_fail_on
  report: reports/planguard-report.html
  json_report: reports/planguard-report.json
  markdown_report: reports/planguard-report.md
```

Query files use `--` directives:

```sql
-- name: orders_by_customer
-- description: Recent orders for a customer
-- params: customer_id=1,250,5000
-- tag: critical=true
SELECT o.id, o.status, o.total, o.created_at
FROM orders o
WHERE o.customer_id = :customer_id
ORDER BY o.created_at DESC
LIMIT 20;
```

Full reference: [docs/configuration.md](docs/configuration.md).

---

## CI/CD in 30 seconds

The repository ships a composite action (`action.yml`) and a reusable workflow
(`.github/workflows/planguard-gate.yml`). A typical GitHub Actions job:

```yaml
jobs:
  performance:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: postgres:16
        env:
          POSTGRES_USER: postgres
          POSTGRES_PASSWORD: postgres
        ports: ["5432:5432"]
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 5s --health-timeout 5s --health-retries 10
    steps:
      - uses: actions/checkout@v4
      - name: Check out PlanGuard (until it is published on PyPI)
        uses: actions/checkout@v4
        with:
          repository: <owner>/planguard
          ref: main
          path: .planguard-action
      - uses: ./.planguard-action
        with:
          config: planguard.yml
          baseline: main
          baseline-file: .planguard-baselines/main.json
          database-url: postgresql://postgres:postgres@localhost:5432/postgres
          report-dir: reports
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: planguard-reports
          path: reports/
```

The composite action (`action.yml`) installs PlanGuard from its own checkout,
optionally imports `baseline-file`, runs `planguard gate` and exits with its
exit code. `planguard gate` exits `10` when regressions exceed the configured
policy, so the job fails without any extra scripting. GitLab CI and baseline-persistence
patterns are covered in [docs/ci-cd.md](docs/ci-cd.md).

---

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Module map, data flow, PlanIR, adapters, storage schema, regression scoring, index advisor, causality layers, API. |
| [docs/cli.md](docs/cli.md) | Every command and option, with examples and exit codes. |
| [docs/configuration.md](docs/configuration.md) | Complete `planguard.yml` reference, environment variables, query file directives, placeholders and `qid` tags. |
| [docs/ci-cd.md](docs/ci-cd.md) | GitHub Actions action/workflow, GitLab CI, baseline persistence strategies, reports and exit codes. |
| [docs/demo.md](docs/demo.md) | End-to-end walkthrough of the demo e-commerce project. |
| [docs/development.md](docs/development.md) | Local setup, unit and integration tests, PostgreSQL test cluster, linting, project layout. |
| [docs/project-status.md](docs/project-status.md) | Implemented-vs-deferred feature inventory, known limitations, technical debt, and the testing-phase handoff checklist. |
| [ROADMAP.md](ROADMAP.md) | Direction: workload intelligence, write-cost-aware indexing, code-to-query attribution, causality, database adapters. |
| [CHANGELOG.md](CHANGELOG.md) | Release history. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution workflow, coding standards, commit expectations. |

---

## Design principles

- **Local-first and private** — SQL, plans, baselines and reports stay on your
  machine; nothing is uploaded anywhere.
- **PostgreSQL-first, database-extensible** — PlanIR and the analysis pipeline
  are database-agnostic in concept; PostgreSQL is the first adapter.
- **Evidence over intuition** — regressions require statistical support and
  effect size; every finding carries reasons, score, confidence and evidence.
- **Safe by default** — benchmarks and `EXPLAIN ANALYZE` always roll back;
  isolated databases are prepared from migrations/seed; non-isolated targets
  are never mutated unless explicitly requested.
- **No mocks in the product** — every command talks to a real PostgreSQL
  database; test doubles exist only in tests.
- **Composable** — every analysis is available as a library, a CLI command, a
  report format and (optionally) a REST endpoint.

---

## License

MIT — see [LICENSE](LICENSE).
