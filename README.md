# PlanGuard

**Open-source, local-first PostgreSQL performance engineering platform.**
PlanGuard captures execution plans, benchmarks queries in isolated databases,
detects performance regressions with statistical evidence, explains *why* they
happened, recommends and tests indexes, and turns all of it into a CI/CD gate.

Everything runs on your machine. There is no mandatory SaaS, no upload, and
the only metadata store is a SQLite file in your project (`.planguard/planguard.db`).

> **Project status:** `0.5.0` (alpha). Stage 5 implementation and local
> acceptance testing are complete with documented limitations; see
> [docs/release/0.5.0-acceptance-report.md](docs/release/0.5.0-acceptance-report.md)
> and [docs/project-status.md](docs/project-status.md). Live Docker/HypoPG,
> GitHub/GitLab publishing, hosted CI and PyPI publication remain unverified
> externally.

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
| **Benchmark** | Runs queries with warmup, repeated timed iterations, named sampling profiles (`quick`/`standard`/`thorough`), warm/cold session cache policy, environment metadata, optional concurrency and dataset scaling, in a scratch database, an ephemeral Docker container, or an external database. |
| **Diagnose** | Plan rules (seq scans, nested loops, row-estimate errors, disk spills, repeated scans, buffer reads) plus SQL anti-pattern analysis (leading-wildcard `LIKE`, functions on columns, deep `OFFSET`, …). |
| **Version** | Stores content-addressed baselines with labels (`main`, `release-1.4`, …), exportable/importable as JSON. |
| **Compare** | Combines latency delta, buffer reads, plan-structure changes and estimate errors into a 0–100 regression score, backed by Welch's t-test, Mann-Whitney U, Cohen's d, bootstrap confidence intervals, noise/sample-sufficiency checks and environment comparability warnings. |
| **Explain** | Layered causality: plan-level → operator-level → statistical → code/commit attribution. |
| **Optimise** | Index advisor with composite/GIN/join-key heuristics, HypoPG verification when installed, redundancy detection, and isolated `index test` for read benefit vs. write overhead. |
| **Gate** | `planguard gate` runs the benchmark, compares against a baseline, writes HTML/JSON/Markdown reports and exits with a stable code for CI. |
| **Discover** | `planguard scan` / `planguard init` inspect the project (frameworks, SQL files, embedded SQL, migrations, seeds, PostgreSQL URLs) without executing code or modifying databases. |
| **Attribute** | Extracts SQL from Python and C# source, reconstructs representative PostgreSQL SQL from SQLAlchemy, Django QuerySet and EF Core LINQ builder chains, and maps it to benchmark queries by `planguard:qid` tag or SQL fingerprint. |
| **Impact** | `planguard impact` builds versioned schema catalogs from migrations (advanced PostgreSQL DDL, composite/partial/expression/covering indexes, constraints, generated columns, partitions, views, sequences; dynamic/conditional SQL annotated as notes), separates confirmed from inferred dependency columns, diffs them, attributes code/SQL/schema changes to affected queries, ranks re-benchmarking priority and proposes fix candidates. |
| **Drift** | `planguard drift` introspects a live PostgreSQL schema (or an isolated migration replay) and compares it with the migration-defined catalog, reporting missing/extra indexes, columns, constraints and type changes. |
| **Verify** | `planguard verify` measures a candidate fix (or several composed candidates) before/after in isolation, compares both against the stored baseline and reports read benefit plus write/storage/lock-contention/throughput trade-offs. |
| **PR check** | `planguard check` benchmarks only changed/affected queries, compares against the target branch baseline, and publishes a GitHub Check run + idempotent PR comment or a GitLab commit status + idempotent MR note (or a local summary). |
| **Workload** | Profiles real traffic from `pg_stat_statements` and replays it with concurrency. |
| **Runtime** | Opt-in Python instrumentation observes queries per application request (SQLAlchemy events, DB-API proxy, Django `execute_wrapper`, WSGI/ASGI middleware), detects and quantifies N+1 patterns, maps observed queries to endpoints, correlates request and DB time, and compares before/after captures with evidence. |

---

## How PlanGuard compares

PlanGuard overlaps with several established tools, and that overlap is real.
The differentiation is the integrated pre-merge workflow, not branding:

| Tool category | Examples | Overlap | Where PlanGuard differs |
|---|---|---|---|
| Plan visualisation / EXPLAIN analysis | pgMustard, explain.depesz, PEV2 | Read and explain a single PostgreSQL plan | PlanGuard stores baselines, scores regressions statistically and runs pre-merge in isolation. |
| Production monitoring and index advice | pganalyze, PoWA, pg_stat_statements dashboards | Observe real production queries and recommend indexes | PlanGuard works on the change set before merge, attributes code/SQL/schema changes to queries and verifies candidate fixes counterfactually. |
| SQL regression benchmarks | RegreSQL | Run SQL query suites and compare results/timings | PlanGuard adds plan-aware regression scoring, causality, parameter sweeps, baselines, CI gating and migration impact. |
| Query drift / SQL linters | QueryDrift, Praxion, SQLFluff-style tools | Detect changed or risky SQL statically | PlanGuard measures real execution plans and ties changed migrations/code to affected queries with measured before/after evidence. |

Technically defensible capabilities in 0.5.0:

- **Application runtime intelligence** — opt-in request-scoped capture for
  Python applications (SQLAlchemy engine events, PEP 249 proxy, Django
  `execute_wrapper`, WSGI/ASGI middleware), observed query-to-endpoint mapping,
  evidence-graded N+1 detection/quantification (excluding batched and constant
  repeats), request/DB-time correlation and before/after comparison with
  structural-versus-timing evidence. Captures never store parameter values,
  raw literal SQL, exception messages, query strings or credentials.
- **Reproducible benchmarks with explicit uncertainty** — named sampling
  profiles, recorded cache policy and environment metadata, environment
  comparability checks, variability/sample-sufficiency reporting, bootstrap
  confidence intervals and plan-vs-timing separation.
- **Advanced PostgreSQL schema modeling with surfaced uncertainty** — complex
  DDL, partial/expression/covering indexes, constraints, generated columns,
  partitions, views and sequences; dynamic/procedural SQL is annotated, not
  expanded; dependency attribution separates confirmed columns from inferred
  ones.
- **Change-to-query attribution** across versioned migration catalogs, changed SQL
  files and application code, with source references and affected schema objects.
- **Live schema introspection and drift detection** against real PostgreSQL
  catalogs, including isolated migration replay for auditing a target without
  mutating it.
- **Dynamic/conditional migration analysis** that marks guards around DDL and
  keeps conditional branches visible instead of silently guessing.
- **ORM SQL reconstruction** for common SQLAlchemy, Django QuerySet and EF Core
  LINQ patterns, plus C# raw/interpolated SQL extraction — refusing to emit
  misleading SQL when a construct cannot be translated.
- **Persistent, version-aware impact records** keyed by schema versions, git
  commit, query fingerprints and changes, with prioritised re-benchmarking.
- **Counterfactual fix verification** in isolation, including multi-fix
  composition, static DDL lock/rewrite-risk analysis, an empirical lock probe,
  and read/write/storage/concurrency/lock-contention/throughput trade-offs.
- **Evidence-backed explanations** using real `EXPLAIN (ANALYZE, BUFFERS)`
  plans, statistics, operator changes and stored baselines.
- **Local-first operation** with no mandatory cloud, account or telemetry.

---

## Requirements

- Python **3.10+**
- PostgreSQL **13+** (tested against PostgreSQL 16)
- Optional: Docker (for `isolation.mode: docker`), [HypoPG](https://github.com/HypoPG/hypopg) (hypothetical-index verification), `pg_stat_statements` (workload profiling)

---

## Installation

The intended installed workflow is:

```bash
pip install planguard
planguard init
planguard scan
planguard benchmark --label main
planguard check --baseline main
```

Releases are built and published from version tags (`v*`) by
`.github/workflows/release.yml` using PyPI trusted publishing and `pypa/gh-action-pypi-publish`.
Once a release tag has been published, install from PyPI:

```bash
python -m pip install planguard            # core CLI + library
python -m pip install "planguard[api]"     # + optional local REST API (FastAPI/uvicorn)
python -m pip install "planguard[dev]"     # + pytest / coverage / pyflakes
```

The release workflow has been authored and validated locally (sdist/wheel build,
wheel content checks, clean-venv smoke tests), but it has not yet run on
GitHub/PyPI. Until the first release is published, install from a source checkout:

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
python -m planguard --version
planguard doctor
```

`planguard` is a normal Python package (`src/planguard/`) and can also be used
as a library (`from planguard.analysis.regression import compare_run`).

---

## Quick start

```bash
# 1. Inspect the project (read-only): frameworks, queries, migrations, seed, DB URL
cd my-project
planguard scan --check-db

# 2. Generate a tailored planguard.yml and query file (auto-exports embedded SQL
#    when no query files exist)
planguard init --database-url postgresql://user:pass@localhost:5432/mydb

# 3. Review the generated config and queries, then capture a baseline
#    (isolated scratch database by default; see docs/configuration.md)
planguard benchmark --label main

# 4. Check connectivity, extensions and tooling
planguard doctor

# 5. Local/PR check: benchmark affected queries and compare with the baseline
planguard check --baseline main

# 6. Analyse the impact of a migration or code change and verify a fix candidate
planguard impact analyze --migration migrations/002_regression.sql
planguard impact candidates latest
planguard verify --file migrations/003_fix.sql

# 7. Compose fix candidates and check a live schema for drift
planguard impact compose <candidate-id-1> <candidate-id-2>
planguard verify --candidate <candidate-id-1> --candidate <candidate-id-2>
planguard drift --replay

# 8. Runtime evidence from an instrumented application
planguard runtime analyze capture.json
planguard runtime compare before.json after.json
```

`planguard init` and `planguard scan` never execute application code or modify
a database. `planguard check` and `planguard gate` exit `10` when regressions
exceed the configured policy; `planguard verify` exits `10` when a fix is only
partially resolved, not resolved or makes things worse; `planguard drift` exits
`10` when the live/replayed schema differs from the migration-defined one
(unless `--no-fail`).

`planguard benchmark` runs inside an isolated database by default: with
`isolation.mode: scratch` (default) it creates a throw-away database on the same
server, applies `migrations_dir`, runs `seed_script`/`seed_sql`, benchmarks, and
drops it afterwards. PlanGuard **never** mutates a non-isolated target database
unless you explicitly opt in (`isolation.mode: none` plus
`benchmarks.setup_target: true`).

The Stage 4/5 e-commerce demo (`demo/ecommerce/`) adds six related tables, raw
SQL and SQLAlchemy ORM queries, parameter sweeps, an N+1 loop with a batched
fix, advanced schema drift, composition, isolated verification and a runtime
capture/compare workflow. Runbook and expected results:
[demo/ecommerce/README.md](demo/ecommerce/README.md).

```bash
cd demo/ecommerce
export PLANGUARD_DATABASE_URL=postgresql://postgres@localhost:5432/postgres
planguard doctor --config planguard.yml
planguard scan --dir . --check-db
planguard benchmark --config planguard.yml --label main
planguard check --config planguard.yml --baseline main --all-queries --no-publish
planguard gate --config planguard-regression.yml --baseline main   # exit 10
```

For the original demo with an intentionally bad query workload, a simulated
regression migration and a fix, see the [demo](docs/demo.md):

```bash
cd demo
export PLANGUARD_DATABASE_URL=postgresql://postgres@localhost:5432/postgres
planguard scan
planguard benchmark --label main                 # healthy schema (migrations 001-003)
planguard gate --baseline main                   # passes
planguard gate --config planguard-regression.yml --baseline main   # fails, exit code 10
planguard impact analyze --config planguard-regression.yml \
  --migration migrations/002_regression.sql --no-code
planguard verify --config planguard-regression.yml --file migrations/003_fix.sql
planguard check --config planguard-regression.yml --all-queries --no-publish
planguard index recommend --config planguard-regression.yml
planguard code map
```

---

## CLI at a glance

| Command | Purpose |
|---|---|
| `planguard init` | Inspect the project and generate `planguard.yml` plus queries (auto-exports embedded SQL, or an example file). |
| `planguard scan` | Read-only project/PostgreSQL discovery: frameworks, query files, embedded SQL, migrations, seed data, DB URL candidates. |
| `planguard analyze` | Capture plans, measure queries, diagnose plans + SQL patterns; optional `--index`. |
| `planguard benchmark` | Benchmark queries and store the run + baselines (`--label main`). |
| `planguard compare` | Benchmark (or load `--run`) and compare against a baseline. |
| `planguard gate` | CI gate: benchmark the full workload → compare → write reports → exit non-zero on regression. |
| `planguard check` | PR/local check: change-impact analysis, changed-query selection, benchmark, compare, GitHub Check/PR comment or GitLab commit status/MR note (or local summary). |
| `planguard impact analyze\|list\|show\|candidates\|compose\|delete` | Persistent, version-aware change-impact analysis, fix candidates and candidate composition. |
| `planguard drift` | Compare migration-defined schema with a live PostgreSQL schema (or an isolated `--replay`). |
| `planguard verify` | Counterfactual fix verification: before/after measurement vs baseline (single or composed fixes) plus write/storage/lock/throughput trade-offs. |
| `planguard report` | Render HTML/JSON/Markdown/terminal reports from stored runs/comparisons. |
| `planguard baseline list\|save\|show\|delete\|export\|import` | Manage labelled, content-addressed baselines. |
| `planguard index recommend` | Missing-index recommendations, redundancy detection, optional HypoPG verification. |
| `planguard index test` | Measure a candidate index's read benefit and write overhead in isolation. |
| `planguard workload profile\|replay` | Capture `pg_stat_statements` traffic and replay it with concurrency. |
| `planguard runtime analyze\|compare` | Analyze request-scoped runtime captures for N+1 patterns and endpoint attribution; compare before/after captures with evidence. |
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
| `10` | **Performance gate/check/verify failed, schema drift detected or runtime comparison regressed** (`RegressionDetected`) |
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
  provider: auto        # auto | github | gitlab | local | none
  check_name: PlanGuard
  publish_check: true
  publish_comment: true
  changed_queries_only: true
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
(`.github/workflows/planguard-gate.yml`). Both default to `mode: check`:
changed-query selection from the impact engine, baseline comparison, HTML/JSON/
Markdown reports, a GitHub Check run and an idempotent PR summary comment. Use
`mode: gate` for the legacy full-workload gate. A typical GitHub Actions job:

```yaml
permissions:
  contents: read
  checks: write
  pull-requests: write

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
        with:
          fetch-depth: 0   # full history so changed-query selection can find the base branch
      - name: Check out PlanGuard (composite action installs from its checkout)
        uses: actions/checkout@v4
        with:
          repository: <owner>/planguard
          ref: main
          path: .planguard-action
      - uses: ./.planguard-action
        with:
          mode: check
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

The composite action installs PlanGuard from its own checkout, optionally
imports `baseline-file`, runs `planguard check` (or `gate`), and exits with its
exit code. Both exit `10` when regressions exceed the configured policy, so the
job fails without extra scripting. `planguard check` never uploads source code
or SQL: only the summary/check metadata is sent to the GitHub or GitLab API
using the workflow token (`GITHUB_TOKEN`, or `PLANGUARD_GITLAB_TOKEN` for
GitLab commit statuses and an idempotent merge-request note). GitLab CI, local
simulation and baseline-persistence patterns are covered in
[docs/ci-cd.md](docs/ci-cd.md).

---

## Documentation

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | Module map, data flow, PlanIR, adapters, storage schema, regression scoring, index advisor, causality layers, API. |
| [docs/cli.md](docs/cli.md) | Every command and option, with examples and exit codes. |
| [docs/configuration.md](docs/configuration.md) | Complete `planguard.yml` reference, environment variables, query file directives, placeholders and `qid` tags. |
| [docs/ci-cd.md](docs/ci-cd.md) | GitHub Actions action/workflow, GitLab CI, baseline persistence strategies, reports and exit codes. |
| [docs/demo.md](docs/demo.md) | End-to-end walkthrough of the original demo project. |
| [docs/security.md](docs/security.md) | Local data handling, runtime-capture privacy, redaction, bounds, retention and CI token safety. |
| [demo/ecommerce/README.md](demo/ecommerce/README.md) | Stage 4/5 e-commerce demo runbook: raw SQL + ORM, migrations, drift, impact, compose, verify, runtime N+1 capture/compare and reports. |
| [docs/orm-support.md](docs/orm-support.md) | Supported/refused ORM extraction patterns, representative-vs-runtime SQL and local validation evidence. |
| [docs/development.md](docs/development.md) | Local setup, unit and integration tests, PostgreSQL test cluster, linting, project layout, contributor roadmap. |
| [docs/project-status.md](docs/project-status.md) | Implemented-vs-deferred feature inventory, known limitations, technical debt, and the testing-phase handoff checklist. |
| [docs/adr/](docs/adr/README.md) | Architecture decision records (local-first/isolation, external safety, conservative ORM, reproducible benchmarks, schema uncertainty). |
| [docs/research/stage-4-competitive-analysis.md](docs/research/stage-4-competitive-analysis.md) | Evidence-based comparison with PostgreSQL performance/migration tools. |
| [docs/research/stage-5-competitive-analysis.md](docs/research/stage-5-competitive-analysis.md) | Stage 5 research: N+1 detection, runtime attribution, workload capture/replay and multi-service correlation landscape. |
| [docs/research/stage-5-technical-feasibility.md](docs/research/stage-5-technical-feasibility.md) | Stage 5 feasibility, selection, privacy design and deferred capabilities. |
| [docs/stage-5-implementation-report.md](docs/stage-5-implementation-report.md) | Stage 5 implementation, validation evidence, demo measurements and limitations. |
| [ROADMAP.md](ROADMAP.md) | Direction: CI providers, workload intelligence, write-cost-aware indexing, deeper causality, database adapters. |
| [CHANGELOG.md](CHANGELOG.md) | Release history. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Contribution workflow, good first issues, coding standards, commit expectations. |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | Contributor Covenant behaviour expectations. |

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
