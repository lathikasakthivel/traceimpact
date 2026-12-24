# Stage 5 implementation report — application performance intelligence (0.5.0)

Date: 2026-12-24

## 1. Scope and result

- **Starting commit:** `8f0d8cdc3fb2726adcfbc0d3557a6742e6c28d9c` (Stage 4,
  version `0.4.0`, local `main`).
- **Final commit:** the local Stage 5 commit on `main` immediately following
  `8f0d8cd` (this report is committed inside it, so its own hash cannot be
  embedded; `git log -1 --format=%H` gives the exact hash reported in the
  handoff). No earlier commits were amended; `8020ddd` (Stage 3 parent) is
  intact.
- **Version:** `0.5.0` (`src/planguard/version.py`, package metadata built
  from it, CLI `--version`/`version`, docs and version tests).
- **Not performed:** no push, tag, GitHub/GitLab release, PyPI publish,
  Docker image publish, deployment or production database change. Final
  end-to-end acceptance testing and production-readiness sign-off remain
  pending explicit approval.

Stage 5 evolves PlanGuard from SQL-level analysis to **application performance
intelligence** within the existing local-first, PostgreSQL-first positioning:
an opt-in, privacy-preserving Python runtime recorder observes executed
queries inside request scopes; an analyzer detects and quantifies N+1 query
patterns from repeated shapes with varying (opaque) bindings, maps observed
queries to observed endpoints and correlates request and database time; and a
comparison report grades before/after captures with structural and timing
evidence. 0.4.0 behaviour, configs, CLI commands, exit codes and databases
remain compatible; the only schema change is an additive SQLite table.

## 2. Research conclusions

Research was completed before implementation:

- [research/stage-5-competitive-analysis.md](research/stage-5-competitive-analysis.md)
  reviews public documentation for APM/database monitoring platforms
  (pganalyze, Datadog DBM, New Relic), OpenTelemetry, `pg_stat_statements`,
  `auto_explain`, RegreSQL, QueryDrift, pg-retest, perf-sentinel, N+1 detector
  libraries and related PostgreSQL tooling. It is a public-documentation
  review, not a hands-on benchmark or security audit; no "first/only" claim is
  made.
- [research/stage-5-technical-feasibility.md](research/stage-5-technical-feasibility.md)
  maps the needs onto existing 0.4.0 foundations (SQL normalisation,
  fingerprinting, pydantic models, SQLite store, CLI/output conventions),
  selects a locally implementable slice and records privacy, compatibility,
  test strategy and deferred items.

Key conclusions:

1. **Automatic N+1 detection/quantification** is feasible locally with
   request-scoped Python hooks and the existing normalisation layer. It
   requires binding-variation evidence (not merely query counts) to separate
   real N+1 loops from legitimate constant repeats and batched calls.
   Implemented now with evidence-graded classifications.
2. **Runtime request/endpoint attribution** is feasible in-process with
   `contextvars` plus SQLAlchemy engine events, a PEP 249 proxy, Django's
   `execute_wrapper`, and WSGI/ASGI middleware. Endpoint attribution should be
   *observed* (explicit route/template or templated path), not statically
   inferred. Implemented now; static endpoint inference deferred.
3. **Privacy-preserving capture** requires never storing raw parameter values,
   raw literal SQL, error messages, query strings or credentials. Normalised
   SQL + opaque keyed binding tokens (`HMAC-SHA256` with a per-capture random
   secret, never exported) provide useful evidence without retaining values.
   Implemented now.
4. **Single-process request↔database correlation** is feasible from observed
   timings (query counts, summed client-side DB time, request duration) with
   explicit "correlation, not causation" caveats. Distributed/multi-service
   traces need propagation/backend decisions and are deferred.
5. **Workload capture/replay with parameters, automated N+1 patch generation,
   EF Core/Npgsql runtime hooks, OpenTelemetry import/export and production
   proxy/packet capture** were deferred or rejected for 0.5.0 (privacy,
   dependency/cross-language cost, operational invasiveness, or lack of safe
   parameter reconstruction). See sections 4 and 11.

## 3. Selected capabilities implemented

| Capability | Implementation |
|---|---|
| Request-scoped runtime observation | `RuntimeRecorder` with `contextvars` scopes, configurable bounds/sampling, opt-in source capture, failure isolation, per-capture random keyed binding tokens |
| Privacy-preserving SQL normalisation | Shared hardened literal redaction in `sql/parser.py` and strict sqlglot + fallback normalisation in `runtime/recorder.py`; no raw params/messages/query strings/DSN credentials stored |
| Integrations | SQLAlchemy engine cursor events; PEP 249 connection/cursor proxy; Django `execute_wrapper` helper; WSGI and ASGI middleware; explicit `recorder.request(...)` context |
| Observed endpoint mapping | `mapping_source` `observed`/`unattributed`; `endpoint_source` `explicit`/`framework_route`/`path_template`/`unattributed`; observed query↔endpoint map |
| N+1 classification and quantification | `analyze_capture`: `batched`, `below_threshold`, `repeated_constant`, `inconclusive_repeat`, `n_plus_one` (high/medium/low confidence); `nplusone_findings` only N+1; redundant executions/time, share of DB time, evidence, endpoints, sources |
| Request/DB correlation | Per-request and per-endpoint summaries with queries, summed observed DB time, request latency and observed-time ratios |
| Before/after comparison | `compare_captures`: structural signals (queries/request materiality, N+1 occurrences) and timing signals only with sufficient requests; per-endpoint and overall verdicts; warnings; evidence strings; `--fail-on-regression` exit `10` |
| Capture I/O and persistence | JSON capture write/load/resolve; additive `runtime_captures` table created with `CREATE TABLE IF NOT EXISTS`; save/get/list/delete/analysis methods; `stored:LABEL` references |
| CLI | `planguard runtime analyze` and `planguard runtime compare` with help text, terminal/JSON output, `-o`, thresholds, `--save-label`, `--stored`, `stored:LABEL`, exit codes `0/2/8/10` |
| Config | Optional `runtime` section with defaults; existing configs load unchanged |
| Demo | `demo/ecommerce/scripts/runtime_demo.py` + `ORMRepository.customer_orders_batched`; real SQLAlchemy execution, capture, analysis, fix and comparison against the seeded demo DB |
| Documentation | Stage 5 research, this report, `docs/security.md`, ADR 0006, and updates to README, architecture, CLI, configuration, ORM support, development, project status, roadmap, changelog and demo runbook |

## 4. Deferred or rejected capabilities

| Capability | Decision | Reason |
|---|---|---|
| Production proxy/packet capture | Rejected for 0.5.0 | Invasive, captures sensitive traffic/parameters, operationally heavy, conflicts with local-first lightweight defaults |
| Full workload replay with captured parameters | Deferred | Parameters are intentionally never stored; safe synthetic/sampled reconstruction is a separate design |
| Automatic SQL/ORM patch generation for N+1 | Deferred | Framework/semantics-specific edits carry high risk; capture + quantification + batched demo shows users how to fix, they edit their code |
| Static endpoint/call-graph inference | Deferred | Fabrication risk; observed mapping with honest provenance meets the goal |
| OpenTelemetry import/export, W3C trace context propagation | Deferred | Adds optional dependency/context mapping decisions; JSON capture is a stable local contract |
| EF Core/Npgsql runtime instrumentation | Deferred | Requires a .NET package/process bridge and dependencies beyond the Python CLI; C# static extraction stays as in 0.4.0 |
| Multi-service graph/distributed correlation/shared runtime store | Deferred | Needs trace context and central aggregation; service label is recorded for future work |
| Automatic git bisection / runtime trend history / retention policy | Deferred | Comparison works on two captures; lifecycle and trend policy remain future work |
| Per-pattern N+1 allow-list / ignore rules | Deferred | Threshold overrides exist; classification remains heuristic and documented |
| N+1 runtime overhead benchmark under production load | Not measured / deferred | Local demo prints measured timings; no production overhead claim is made |

## 5. Architecture and modules

New package: `src/planguard/runtime/`

| Module | Responsibility |
|---|---|
| `recorder.py` | `RuntimeRecorder`, `RequestScope`, request context, sampling/bounds, privacy-safe normalisation, canonical binding JSON, keyed binding tokens, source capture, error isolation, `recorder_from_config`, `template_path` |
| `analyzer.py` | `analyze_capture`, per-request grouping by `shape_key`, pattern classification, quantification, endpoint/query/request summaries and notes |
| `compare.py` | `compare_captures`, endpoint comparison, structural/timing rules, verdicts, warnings, evidence |
| `capture.py` | `write_capture`, `load_capture_file`, `resolve_capture_ref` (`file` or `stored:LABEL`) |
| `integrations.py` | `InstrumentedCursor`, `InstrumentedConnection`, `instrument_connection`, `instrument_sqlalchemy`, `django_execute_wrapper`, `django_instrumentation`, `RuntimeMiddleware`, `ASGIRuntimeMiddleware` |
| `__init__.py` | Public re-exports |

Other changes:

- `src/planguard/models/runtime.py` (+ exports in `models/__init__.py`):
  `RuntimeSource`, `QueryEvent`, `RuntimeRequest`, `RuntimeCaptureMetadata`,
  `RuntimeCapture`, `RepeatedPattern`, `QueryEndpointUsage`, `QuerySummary`,
  `EndpointSummary`, `RuntimeRequestSummary`, `RuntimeAnalysis`,
  `RuntimeEndpointComparison`, `RuntimeComparisonReport`, `operation_label`.
- `src/planguard/sql/parser.py`: shared literal redaction
  (`SQL_LITERAL_NODES`, `redact_sql_literal()`, hardened fallback scanner)
  used by parser normalization and runtime normalization.
- `src/planguard/config.py`: `RuntimeConfig` (`service`, `environment`,
  `sample_rate`, `max_events`, `max_requests`, `capture_source`,
  `min_repetitions`, `min_distinct_bindings`, `min_requests_for_comparison`).
- `src/planguard/storage/sqlite_store.py`: additive `runtime_captures` table
  plus `save_runtime_capture`, `get_runtime_capture`,
  `get_runtime_capture_by_label`, `get_runtime_analysis`,
  `list_runtime_captures`, `delete_runtime_capture`, `runtime_stats`. Existing
  tables and `stats()` dict shape unchanged.
- `src/planguard/cli/commands/runtime.py` + registration in `cli/main.py`.
- `src/planguard/version.py`: `0.5.0`.
- `demo/ecommerce/repository.py` (`customer_orders_batched`, with
  `selectinload` for items and payments) and
  `demo/ecommerce/scripts/runtime_demo.py`.

Key design decisions and trade-offs are recorded in
[ADR 0006](adr/0006-runtime-capture-and-analysis.md).

### Data flow

```
application request (FastAPI/Flask/Django/WSGI/ASGI or explicit scope)
  -> opt-in hooks (SQLAlchemy events / PEP 249 proxy / Django execute_wrapper)
  -> RuntimeRecorder (normalised SQL, opaque binding token, timing, error class)
  -> RuntimeCapture (JSON, local, bounded, privacy-preserving)
       -> analyze_capture -> RuntimeAnalysis (endpoints, query↔endpoint map,
                             N+1 findings/repeated patterns, request correlation)
       -> compare_captures -> RuntimeComparisonReport (verdicts + evidence)
       -> SQLiteStore runtime_captures (stored:LABEL) / CLI output
```

## 6. New CLI commands

One new group with two commands (no redundant commands); full reference in
[docs/cli.md](cli.md#planguard-runtime):

- `planguard runtime analyze [CAPTURE] [--stored LABEL]
  [--save-label LABEL] [--min-repetitions N] [--min-distinct-bindings N]
  [--format terminal|json] [-o FILE]`
- `planguard runtime compare BEFORE AFTER [--min-requests N]
  [--format terminal|json] [-o FILE] [--fail-on-regression]`

`BEFORE`/`AFTER`/`CAPTURE` accept file paths or `stored:LABEL`. Input errors
(missing/invalid capture, unknown label, bad `stored:` reference) exit `2`;
store errors exit `8`; `--fail-on-regression` exits `10` on overall
`regressed`/`mixed`. JSON stdout remains valid with `--save-label` (the save
confirmation goes to stderr) and when `-o` is used. Reading `stored:LABEL`
re-runs analysis with the current thresholds/config on stored capture content
(content equal apart from new analysis `id`/`created_at`).

## 7. Validation evidence

### Environment

- Windows host, PowerShell 5.1; Python `3.13.1` (default interpreter); optional
  Python 3.10–3.12 installations not exercised in this stage.
- Local throw-away PostgreSQL `16.11` cluster on port `55432` (DSN
  `postgresql://postgres@localhost:55432/postgres`); only throw-away
  `planguard_*` databases created/dropped; standalone demo database
  `planguard_ecommerce_demo`.
- SQLAlchemy `2.0.38`, psycopg2 `2.9.11`; optional Django `6.0.11` installed
  into a scratch directory outside the repository for the optional live test.
- Build: `build 1.3.0`; `twine` from an existing temporary tool venv (not a
  project dependency). Docker daemon unavailable; HypoPG not installed.

### Automated tests (run after final code changes)

| Suite | Command | Result |
|---|---|---|
| Static lint | `python -m pyflakes src/planguard tests` (+ demo scripts) | Clean |
| Unit + non-integration | `python -m pytest -o addopts="" -q -m "not integration" tests/unit` | **707 passed, 2 skipped, 1 deselected** in 94.40s. Skips: optional Django absent from default path (`test_orm_validation.py`), POSIX file-mode test on Windows (`test_runtime_capture.py`); deselected: one integration-marked test in `test_isolation.py`. |
| New runtime unit tests | `python -m pytest -o addopts="" -q -m "not integration" tests/unit/test_runtime_{recorder,analyzer,compare,capture,storage,integrations,cli}.py` | **155 passed, 1 skipped** in 7.95s (POSIX permissions test skipped on Windows) |
| Demo consistency tests | `tests/unit/test_demo_ecommerce.py` | **5 passed** (includes batched method + runtime script assertions) |
| Integration (default env) | `$env:PLANGUARD_TEST_DATABASE_URL="postgresql://postgres@localhost:55432/postgres"; python -m pytest -o addopts="" -q -m integration tests/integration` | **20 passed, 2 skipped** in 85.47s. Skips: HypoPG unavailable (`test_postgres.py`), optional Django not on `PYTHONPATH` (`test_stage5_postgres.py`). |
| Stage 5 live integration with optional Django | same + `PYTHONPATH=%TEMP%\opencode\planguard-django` on `tests/integration/test_stage5_postgres.py` | **3 passed** in 9.53s (psycopg2 DB-API, SQLAlchemy, Django execute wrapper) |

Note: an initial integration run executed concurrently with the full unit
suite caused one timing-sensitive Stage 2 `verify` assertion to fail
(`not_resolved` instead of `resolved`); the test passed when run alone and the
full integration suite then passed 20/2 skipped when run without competing
CPU load. This is recorded as local timing noise, not hidden.

Stage 5 integration coverage (`tests/integration/test_stage5_postgres.py`):

- live psycopg2 proxy: `execute`, `executemany`, parameter variation, literal
  and secret absence from JSON, error request recorded with class name but no
  message, N+1 finding, query↔endpoint map, request correlation;
- live SQLAlchemy 2.0.38: N+1 loop (7 queries/request) vs batched (2
  queries/request), 3 requests each, N+1 findings removed, redundant work
  zeroed, comparison verdict `improved` with structural evidence;
- optional live Django 6.0.11 `execute_wrapper`: 7 queries, normalised SQL,
  opaque binding variation, N+1 finding.

### Demo results (local measured)

Commands from `demo/ecommerce/` with the local PG 16.11 cluster:

```bash
python scripts/setup_demo_db.py --recreate --orders 1000
python scripts/runtime_demo.py --dsn postgresql://postgres@localhost:55432/planguard_ecommerce_demo --requests 5
python -m planguard runtime analyze reports/runtime/before.json --format json
python -m planguard runtime analyze reports/runtime/before.json --save-label before --format json
python -m planguard runtime compare stored:before reports/runtime/after.json --format json
```

Seed: 125 customers, 125 products, 1000 orders, 2455 order items, 1000
payments, 250 inventory rows (migrations 001–003). Selected customer 2 (166
orders, page limit 20), 5 requests per capture, correct and error-free.

| Signal | Before (N+1 loop) | After (batched fix) |
|---|---|---|
| Queries/request | 41.00 | 3.00 |
| N+1 findings | 2 | 0 |
| N+1 occurrences | 10 | 0 |
| Redundant executions | 190 | 0 |
| Redundant observed DB time | 201.681 ms | 0.000 ms |
| Observed request latency median | 278.385 ms | 35.132 ms |
| Observed request latency p95 | 343.956 ms | 39.258 ms |
| Observed DB time per request | 43.935 ms | 4.282 ms |

Comparison: verdict `improved`, summary `Overall: improved (1 improved
endpoint(s)).`, evidence includes
`queries/request 41.00 -> 3.00 (-92.7%) [material]`,
`DB time/request 43.935 -> 4.282 ms (-90.2%)`,
`request latency median 278.385 -> 35.132 ms (-87.4%)`,
`request latency p95 343.956 -> 39.258 ms (-88.6%)`,
`N+1 occurrences 10 -> 0`, `redundant DB time 201.681 -> 0.000 ms`. Structural
check: PASS. Analysis of the before capture: 5 requests, 205 query events, 2
N+1 findings. CLI JSON output parsed cleanly for both analyze and compare;
`--save-label before` + `stored:before` round-trip worked. Structural counts
are deterministic for the seed; timings are illustrative local measurements
and vary between runs (an earlier run measured 344.933 ms → 41.195 ms median
with the same structure).

### Packaging validation

- `python -m build` produced `dist/planguard-0.5.0-py3-none-any.whl` and
  `dist/planguard-0.5.0.tar.gz`; wheel contains `planguard/runtime/*`, the
  CLI runtime module, report templates and the license metadata.
- `twine check` passed for both artifacts.
- Clean-venv install of the `0.5.0` wheel: `planguard --version` and
  `python -m planguard --version` print `planguard, version 0.5.0`;
  `planguard runtime --help` lists analyze/compare; `planguard init --dir .`
  generated `planguard.yml` and `queries/example.sql` successfully.
- Nothing was published. Existing `dist/` artifacts for 0.3.0/0.4.0 were left
  untouched.

## 8. Security and privacy

Implemented as designed in [security.md](security.md):

- SQL stored normalised only; raw literal strings/numbers, prefixed literals,
  dollar-quoted bodies and placeholders are redacted by the shared parser
  helper and hardened recorder fallback; unterminated literals drop the
  remainder.
- Parameter values are never stored/hashed/logged; only counts and
  per-capture secret HMAC-SHA256 binding tokens (16 hex chars) are retained.
  The random secret is never exported.
- Error messages are never stored (exception class only); query strings are
  never read from URLs; endpoints are templated; source capture is opt-in.
- Capture metadata contains no DSNs/connection objects/credentials.
- Recorder/hook failures are caught and counted (`internal_errors`), and do
  not alter query results, transactions or exception propagation.
- Bounds (`max_events`, `max_requests`) and request-level sampling are
  enforced with truncation/sampling counters and notes.
- Capture JSON files are written owner-only on POSIX (best-effort), saved
  captures live in the local SQLite store, and there is no automatic
  external call, telemetry or upload. Retention/pruning is manual and
  documented.
- Tests cover secret/parameter/error-message absence, literal-redaction edge
  cases, token determinism/difference, hooks not leaking/crashing, SQLite
  backward compatibility with a simulated 0.4.0 database, and CLI JSON
  validity.

## 9. Backward compatibility

- Existing configs without `runtime` load unchanged; new `RuntimeConfig` has
  defaults and `extra="forbid"` still rejects typos.
- Existing SQLite databases open unchanged; `runtime_captures` is created with
  `CREATE TABLE IF NOT EXISTS`. `SQLiteStore.stats()` still returns the exact
  pre-0.5.0 keys; `runtime_stats()` is separate.
- All pre-existing CLI commands and exit codes are untouched; the new
  `runtime` group adds no dependency and does not connect to a database.
- Existing tests were updated only for the version bump (`0.5.0`) and where
  new demo assets required consistency assertions; no existing test was
  weakened or removed.
- One bug fix in the new DB-API proxy: executions without parameters (or via
  `executemany`) record zero bindings instead of a bogus single binding.

## 10. Limitations and known weaknesses

- N+1 classification is heuristic: legitimate per-item loops, retries/polling
  or dynamic SQL can be flagged unless `min_repetitions` /
  `min_distinct_bindings` are tuned; there is no per-pattern allow-list.
- Runtime capture is Python-only (SQLAlchemy, PEP 249/psycopg2-style
  connections, Django `execute_wrapper`, WSGI/ASGI, explicit scopes). Async
  drivers with unusual wrappers, multi-process workers, EF Core/Npgsql and
  distributed traces are not covered.
- Measurements are client-observed driver timings, not server `EXPLAIN`
  plans; concurrent queries can overlap so summed DB time/share is a relative
  correlation signal. Timing comparisons require enough observed requests on
  both sides; small samples/warnings are surfaced rather than silently
  compared.
- Captures are metadata artifacts (normalised SQL shapes, route names,
  service/environment labels, optional source paths); handle them as internal
  data. No automatic retention/pruning exists. Overhead under production load
  was not measured.
- Demo timings are local/illustrative; no production improvement claim is
  made beyond the measured structural and local timing results.
- Prior-stage deferred items remain: Docker isolation unverified, HypoPG
  unverified, live GitHub/GitLab publishing unverified, GitHub-hosted
  workflows and PyPI trusted publishing not run, PostgreSQL 13–15 and Python
  3.10–3.12 not exercised locally, Linux/macOS runtime not exercised in this
  environment, static ORM/C# extraction limitations remain as documented.

## 11. Unverified integrations and next steps

- Optional Django live test was run locally with `6.0.11` installed into a
  scratch directory outside the repository; Django is not a dependency and the
  default suite skips that test when Django is absent.
- EF Core/Npgsql runtime hooks, OpenTelemetry/OTel import-export, multi-service
  distributed correlation, shared/PostgreSQL metadata store and production
  proxy capture are unimplemented/deferred.
- Next steps: address the deferred final acceptance checklist (Docker, HypoPG,
  live CI publishers, PyPI, supported Python/PostgreSQL matrix, Linux/macOS),
  consider per-pattern N+1 ignore configuration, retention/pruning for saved
  captures, and an optional OTel/JSON import path; do not publish until the
  project owner approves final acceptance.

## 12. Git status at handoff

- Branch: `main`; starting HEAD `8f0d8cdc3fb2726adcfbc0d3557a6742e6c28d9c`;
  Stage 5 changes are consolidated into one local commit on `main` containing
  code, tests, demo assets, docs and this report. Generated demo artifacts
  (`demo/ecommerce/reports/runtime/*.json`, `.planguard/`) are ignored and not
  committed.
- **Explicit confirmation:** nothing was pushed to any remote, no tag was
  created, no GitHub/GitLab release or PyPI/package publish was performed, no
  container image was published, and nothing was deployed to production.
