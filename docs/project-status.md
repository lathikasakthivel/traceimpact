# Project status

**Version:** `0.1.0` (alpha)
**State:** implementation and internal validation complete; **final
end-to-end acceptance testing and production-readiness sign-off are pending**.

This document is the honest inventory of what is implemented, what is
deliberately deferred, what is known to be weak or unverified, and the
checklist for the final testing phase. Nothing in this repository should be
read as a production-readiness claim until the handoff checklist at the end
has been executed and signed off.

---

## 1. Implemented feature inventory

Status legend: **Done** — implemented and covered by unit tests (and
integration tests where marked); **Done (library only)** — implemented and
tested as a library API but not wired into a CLI command; **Partial** — works
with documented limitations.

### Core

| Feature | Status | Notes |
|---|---|---|
| `planguard.yml` configuration with defaults, env expansion `${VAR}` / `${VAR:-default}`, strict unknown-key rejection | Done | `config.py`, pydantic v2, `extra="forbid"` on every section. |
| Stable error hierarchy and exit codes (`0,1,2,3,4,5,6,7,8,10,130`) | Done | `errors.py`, mapped in `cli/main.py`. |
| Config discovery (cwd + parents; `--config` override) | Done | |
| Git metadata (commit, branch) attached to runs/baselines when inside a repo | Done | Graceful when not a git repo. |
| Optional local REST API (`planguard serve`) | Done | Requires the `api` extra (FastAPI/uvicorn); no auth; localhost by default. |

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
| Schema-change parsing (`CREATE INDEX`, `DROP INDEX`, `DROP TABLE`, `ALTER TABLE … DROP COLUMN`, `ALTER COLUMN … TYPE`) | Done (library only) | Exported from `planguard.sql`; not yet surfaced in diagnostics/CLI. |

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
| SQLite metadata store (baselines, label bindings, runs, comparisons, reports) | Done | Zero-config; local file. |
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
| `tag_sql`, `strip_qid`, unified-diff parsing and change-to-query attribution | Done (library only) | Not yet exposed as a CLI command. |

### CLI, CI/CD, demo, docs

| Feature | Status | Notes |
|---|---|---|
| CLI commands: `init`, `analyze`, `benchmark`, `compare`, `gate`, `report`, `baseline list/save/show/delete/export/import`, `index recommend/test`, `workload profile/replay`, `code extract/map`, `doctor`, `serve`, `version` | Done | `--config` is a per-command option. |
| GitHub Actions composite action (`action.yml`) | Done (not run on GitHub-hosted runners yet) | Installs from its own checkout; optional baseline import; gate; env-passed inputs. |
| Reusable GitHub workflow (`.github/workflows/planguard-gate.yml`) | Done (not run on GitHub-hosted runners yet) | PostgreSQL service container, install, baseline import, gate, job summary, artifact upload. |
| Repository CI workflow (`.github/workflows/ci.yml`) | Done (not run on GitHub-hosted runners yet) | Unit matrix 3.10–3.13, integration with `postgres:16`, demo end-to-end. |
| Demo project (schema, regression + fix migrations, seed, queries, app, two configs, reports) | Done | Verified locally against PostgreSQL 16.11. |
| Documentation set (`README.md`, `docs/*.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `ROADMAP.md`) | Done | |
| Unit test suite | Done | 267 tests passing (unit, no database required). |
| Integration test suite (`tests/integration/test_postgres.py`) | Done | 10 passed + 1 skipped locally (HypoPG unavailable); full suite 278 passed, 1 skipped. |

---

## 2. Deferred / not implemented

These are intentional boundaries of the 0.1.0 scope, not hidden gaps. The
architecture leaves room for each.

| Area | Deferred item | Rationale / current state |
|---|---|---|
| Database adapters | MySQL and other engines | PostgreSQL-first; only `postgres` is registered. `PlanIR` is database-agnostic in concept, but node types and plan parsing are PostgreSQL-specific today. |
| Metadata store | Shared/team PostgreSQL store, remote baseline server | SQLite only; team sharing is handled by baseline export/import files. |
| Code attribution | Non-Python languages (JS/TS, Go, Java, Ruby, …) | Python extractor only; mapper and fingerprint matching are language-agnostic. |
| Code attribution | Full ORM query reconstruction (Django queryset → SQL, SQLAlchemy Core/ORM builders) | ORM builder calls are recorded as `orm_builder` markers without SQL text; they cannot be fingerprint-matched. |
| Code attribution | CLI for diff/PR change attribution (`attribute_changes`, `parse_unified_diff`) | Library-only today. |
| Schema-change intelligence | Migration risk analysis (e.g. "this `DROP INDEX` affects queries X, Y") using `parse_schema_changes` | Parser and data model exist; not wired into diagnostics or the CLI. |
| Workload intelligence | Replaying parameterised (`$1`) statements by sampling bind values from `pg_stat_statements` | Filtered out of replay today; query text has placeholders anyway. |
| Workload intelligence | Faithful write-workload replay | Every statement runs in a rolled-back transaction; DML is filtered/rolled back, so write amplification is not modelled. |
| Index advisor | Partial indexes, expression indexes, covering `INCLUDE` columns, index-only-scan visibility, bloat/fillfactor, cost-model calibration | Heuristic candidates are composite/single B-tree and trigram GIN; HypoPG verifies read cost only when installed. |
| Index advisor | Automatic index application to migrations | Recommendations and tests only; PlanGuard never edits migrations. |
| Regression analysis | Trend/history analysis across many runs, automatic `git bisect` over commits, commit-level bisecting | Single baseline-vs-current comparison per run. |
| Reporting | Charts/time-series in HTML, PR comment bot, hosted dashboard | Static self-contained HTML/Markdown/JSON; integrations show how to post comments with existing CI actions. |
| API | Authentication, TLS, write/mutation endpoints, pagination beyond `limit` | Local-only FastAPI app; binds `127.0.0.1` by default. |
| Packaging | PyPI release, Docker image, standalone binaries | Install from source checkout or git URL (`pip install "planguard @ git+…"`). |
| Baseline management | Garbage collection / retention policy | `baseline delete` by id or label only. |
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
4. **The demo and integration suites have been exercised on Windows with a
   local PostgreSQL 16.11 cluster only.** Linux CI behaviour (PostgreSQL 16
   service container, bash steps) is expected to work but unverified.
5. **Python versions 3.10–3.12 have not been executed locally** (local runs
   used 3.13); the CI matrix covers them.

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
8. **`index test` in `mode: none` with `--allow-external` creates a real index
   on the target database** and drops it afterwards. If the process is killed
   between creation and drop, the index can remain. Prefer `scratch`/`docker`.
9. **`--write-sql` is executed as raw SQL without `:name` placeholder
   translation** and is measured in a rolled-back transaction; the same
   non-transactional side-effect caveat as (6) applies.
10. **Scratch isolation requires `CREATEDB`** on the role connected to the
    maintenance database, and the maintenance database must be reachable on
    the same server. Managed PostgreSQL services that disallow `CREATE
    DATABASE` need `docker` or `none`.
11. **`--no-isolation` does not imply read-only**: it skips migrations/seed
    unless `setup_target: true`, but benchmarked SQL itself is still executed
    (and rolled back) against the target.

### Measurement quality

12. **Sub-millisecond queries are noisy on laptops and shared CI runners.**
    The demo's healthy config gates on `critical` for that reason. Default
    thresholds (`latency_pct: 20`, `p_value: 0.05`, `min_effect: 0.3`,
    `min_iterations_for_stats: 5`) are reasonable starting points, not
    universal defaults; calibrate per workload.
13. **Severity starts from the p95 latency delta** even when statistics are
    unavailable (fewer than `min_iterations_for_stats` samples); confidence is
    capped in that case, but the verdict still counts the finding.
14. **Latency is measured client-side per statement** (`measure()` wall clock
    around execute + fetch); network latency to a remote database is included.
    `EXPLAIN ANALYZE` execution time is recorded separately.
15. **Concurrency is fixed per run** (no open-loop arrival-rate model), and
    each worker opens its own connection without pooling.
16. **Row counts and buffer figures come from a single `EXPLAIN ANALYZE`**
    at the start of each query's measurement, not from every iteration.
17. **`workload profile` requires `pg_stat_statements` to be installed and
    preloaded** (`shared_preload_libraries`); otherwise profiling fails with an
    adapter error. Replay of profiles works without it.
18. **Workload replay drops parameterised statements, session control and
    DDL** and rolls back every statement, so its throughput is not a faithful
    production write load.

### Functional limitations

19. **PlanIR vocabulary is PostgreSQL-shaped** (`Seq Scan`, `Bitmap Heap
    Scan`, `Buffers`, …). A second adapter will need a normalisation mapping
    onto shared concepts, which may adjust diagnostics/plan-diff rules.
20. **SQL anti-patterns and index heuristics are sqlglot-based** and cover
    common cases; unusual SQL (stored procedures, dynamic SQL, exotic casts,
    vendor extensions) may fall back to the regex normaliser or be skipped.
21. **Index coverage checks use column prefixes and method equality**;
    expression indexes, opclasses, collations, partial predicates and
    `INCLUDE` columns are not modelled, so a candidate may be recommended even
    when a suitable expression/partial index exists.
22. **Storage estimates for index candidates are heuristics** unless live
    relation stats are available; write overhead is qualitative without
    `--write-sql`.
23. **Baselines match by `query_id` first, then by SQL fingerprint.** A
    renamed query still matches by fingerprint when the SQL is unchanged, but
    if both a renamed query and another query reuse the old id, the id match
    wins. Baselines are never garbage-collected automatically; use `baseline
    delete` or remove the metadata file to prune.
24. **SQLite store is single-writer**; concurrent CI jobs sharing one metadata
    file on a network share are not supported.
25. **`planguard gate` always writes all three report formats** unless
    disabled with `--no-html/--no-json/--no-markdown`; there is no per-format
    config switch. With multiple dataset sizes, only the worst pair determines
    the exit code, and files get `.ds<size>` suffixes.
26. **The optional REST API has no authentication and limited pagination**
    (`limit` only); it is intended for localhost use.
27. **No PyPI release**: CI docs use git URLs / checkout installs.
28. **Windows-specific:** Docker isolation invokes the `docker` CLI and was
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
- `sql/dependencies.py` (`parse_schema_changes`) and
  `code_attribution/mapper.py` (`attribute_changes`, `parse_unified_diff`) are
  tested library APIs without CLI surfaces yet.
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

### B. Automated suites

- [ ] `python -m pyflakes src/planguard tests` — clean.
- [ ] `python -m pytest -o addopts="" -q -m "not integration"` — all unit
      tests pass on every supported Python version.
- [ ] `PLANGUARD_TEST_DATABASE_URL=<maintenance-db> python -m pytest -o addopts="" -q -m integration tests/integration`
      — all integration tests pass, with only environment-dependent skips
      (HypoPG when not installed).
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

### E. CI/CD acceptance (on GitHub/GitLab or equivalent)

- [ ] Push the repository to a test remote and confirm `.github/workflows/ci.yml`
      passes all three jobs (unit matrix, integration, demo).
- [ ] Call `.github/workflows/planguard-gate.yml` from a sample repository with
      a `baseline-file` export; confirm the gate passes on the healthy schema,
      fails with `10` on the regression, the Markdown summary appears in the
      job summary, and reports are uploaded.
- [ ] Use the composite action (`action.yml`) in a sample workflow with a
      PostgreSQL service container; confirm inputs (`config`, `baseline`,
      `baseline-file`, `fail-on`, `database-url`, `report-dir`, `extra-args`)
      behave as documented.
- [ ] Verify the GitLab CI example from `docs/ci-cd.md` (or adapt and note any
      differences).
- [ ] Confirm no secrets/DSNs leak into logs or reports.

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

### G. Documentation review

- [ ] Re-read `README.md`, `docs/cli.md`, `docs/configuration.md`,
      `docs/ci-cd.md`, `docs/demo.md`, `docs/architecture.md`,
      `docs/development.md` against actual behaviour; fix any drift.
- [ ] Confirm `docs/project-status.md` reflects the final tested state and
      remaining limitations.
- [ ] Update `CHANGELOG.md` with the tested release/commit.
- [ ] Decide the version/status change (e.g. `0.1.0` → beta) and only then
      declare production readiness.

### H. Sign-off

- [ ] Record environment details (OS, Python, PostgreSQL, Docker, HypoPG,
      pg_stat_statements), commands run, results and any accepted limitations.
- [ ] Review remaining technical debt in section 3 and either fix or
      explicitly accept each item.
- [ ] Obtain explicit approval to declare the release production-ready.
