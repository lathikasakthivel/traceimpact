# Stage 5 technical feasibility

Date: 2026-12-24. This document records the feasibility assessment and selected
scope for PlanGuard 0.5.0 ("application performance intelligence"). Companion
documents: [stage-5-competitive-analysis.md](stage-5-competitive-analysis.md)
and [../stage-5-implementation-report.md](../stage-5-implementation-report.md).

## 1. Constraints carried forward

- Local-first: SQLite metadata, local JSON captures, no mandatory service,
  account, telemetry or network call.
- PostgreSQL-first and change-to-verification positioning. No second database
  adapter in this stage.
- Python 3.10+ compatibility, Windows + POSIX paths.
- Backward compatibility: existing `planguard.yml` files, CLI commands, exit
  codes and SQLite databases must keep working. Any schema addition must be
  additive (`CREATE TABLE IF NOT EXISTS` executed on store open).
- No new required runtime dependencies. SQLAlchemy/Django integrations import
  lazily and only when the application already uses them.
- Never collect raw parameter values by default; never store connection strings
  or credentials in captures; instrumentation faults must not crash the host
  application.

## 2. Extension points in 0.4.0

| Need | Existing foundation to reuse |
|---|---|
| SQL normalisation / fingerprinting | `planguard.sql.parser.normalize_sql`, `fingerprint_sql`, `split_sql_statements`, `quiet_sqlglot` |
| Request/workload models and reporting style | `planguard.models.*` (pydantic v2), rich tables in CLI commands |
| Local metadata store | `SQLiteStore` with `executescript(SCHEMA)` and `INSERT OR REPLACE` patterns |
| Config | `Config` pydantic model with `extra="forbid"` sections; add optional `runtime` section with defaults |
| Thresholds / output conventions | `thresholds.latency_pct`, `--format terminal|json`, `-o/--output`, `RegressionDetected` exit `10` |
| Benchmark/impact/verify loop | Existing baseline, `impact`, `verify`, `drift`, `code map`; runtime captures sit alongside them and do not replace them |
| Git metadata | `planguard.git_utils.current_commit/current_branch` (optional, degrades gracefully) |

## 3. Selected 0.5.0 scope

### 3.1 Runtime observation core (`planguard.runtime.recorder`)

- `RuntimeRecorder` holds bounded per-request query events and metadata.
- Request scopes use `contextvars` so sync threads and async tasks are isolated.
  Nested request scopes reuse the outer scope. Queries recorded outside any
  request scope are stored as single-event unattributed requests; they are not
  grouped into synthetic loops (avoids false N+1 across background calls).
- Configurable `max_events`, `max_requests`, request-level `sample_rate`
  (deterministic seed optional for tests), and optional `capture_source`
  (stack-frame lookup, off by default for overhead).
- Failure isolation: all recorder entry points swallow internal errors and
  increment an `internal_errors` counter; instrumentation hooks also guard
  exceptions. Application query execution and exceptions are unaffected.
- Sampling is applied per request (or per unscoped query). Counts in a sampled
  capture are **observed counts**, not extrapolated totals; analysis notes this.

### 3.2 Privacy-preserving data capture

| Data | Decision | Rationale |
|---|---|---|
| SQL text | Store normalised SQL only (literals/placeholders replaced) computed with sqlglot; on parse failure use a hardened fallback that also strips dollar-quoted strings and numbers | Prevents literal/PII exfiltration via SQL text |
| Parameters | Never stored, hashed or logged. Only `bindings` count and an opaque `binding_key` | Needed to distinguish N+1 parameter variation from constant repeats |
| Binding token | `HMAC-SHA256(per-capture random secret, raw_sql + canonicalised_parameters)[:16]`; secret never exported | Equality within a capture is preserved; no offline brute-force of IDs from the capture |
| Parameter serialisation | Canonical JSON for primitives/containers/dates/Decimal/UUID/bytes; unsupported objects collapse to a type marker | Deterministic without `repr` leaks; conservative (may under-detect rather than invent variation) |
| Errors | Exception class name only | Messages can contain data |
| Endpoint | Framework route/explicit label when supplied; otherwise templated path (digits/UUID/hex segments replaced) without query string | Removes volatile identifiers, query strings and secrets |
| Source location | Optional with `capture_source=True`; relative path where possible, line, function | Needed for "where in code" evidence; off by default |
| Request/query metadata | Service, environment, git commit/branch, Python/platform, ORM/driver labels, timings | Useful comparison context; no DSNs/secrets |

Capture files are written as UTF-8 JSON with best-effort owner-only permissions
on POSIX (`0600`). Captures are still metadata artifacts: documentation warns
against committing captures containing sensitive route names or paths.

### 3.3 N+1 detection and quantification (`planguard.runtime.analyzer`)

Inputs: one `RuntimeCapture`. For each request, group query events by:

1. `fingerprint` (normalised SQL hash, ignores literal/param values), then
2. `shape_key` derived from normalised SQL with `IN (?, ...)` list cardinality
   collapsed to `IN (?)` so varying batch list sizes do not fragment groups.

Per group compute: execution count, distinct `binding_key` values, all-ok flag,
statement type (`select|insert|update|delete|other`), distinct source
locations, per-request and aggregate DB time. Non-request metadata:
endpoint/method, request duration (when measured), sampling/truncation flags.

Classification rules (defaults: `min_repetitions=5`,
`min_distinct_bindings=2`, configurable in `runtime` config and CLI):

- **`batched`** - any `executemany`/batch marker; never an N+1 finding.
- **`below_threshold`** - count < `min_repetitions`.
- **`repeated_constant`** - count >= threshold but only one distinct binding;
  reported separately as a legitimate repeated/constant pattern, not N+1.
- **`inconclusive_repeat`** - count >= threshold, at least 2 bindings but
  variation ratio `< 0.5` (mostly identical repeats, few variants). Confidence
  `low`; kept out of `nplusone_findings`.
- **`n_plus_one`** - count >= threshold, distinct bindings >=
  `min_distinct_bindings`, variation ratio >= 0.5.
  - `confidence="high"`: ratio >= 0.8, statement type `select`, all executions
    succeeded, and if source locations were captured they are consistent
    (one distinct source file:line).
  - `confidence="medium"`: ratio 0.5-0.8, or DML/other statement type, or
    execution errors are present, or multiple source locations.
- **Quantification**: per request, `redundant_executions = max(0, count - 1)`
  and `redundant_db_time_ms = total_db_time_ms - median_db_time_ms` (one
  execution is treated as inherent). Aggregate findings sum redundant time and
  executions across requests, report max executions per request, observed
  endpoints, source locations, evidence strings and share of total captured DB
  time. Threshold and capture-truncation/sampling caveats are surfaced in
  notes.
- **Confidence caveats**: heuristic by design; legitimate per-item loops,
  dynamic SQL, retries and polling need threshold tuning. `nplusone_findings`
  only contains `n_plus_one` candidates with high/medium confidence; low
  confidence stays in `repeated_patterns` with classification.

### 3.4 Endpoint mapping and request/DB correlation

- Endpoint provenance is explicit: `mapping_source` is `observed` or
  `unattributed`; `endpoint_source` is `explicit|framework_route|path_template|
  unattributed`. No static/guessed endpoint mapping in 0.5.0.
- WSGI/ASGI middleware uses an optional endpoint resolver (e.g. app route
  template) or a masked path template. The framework-neutral
  `recorder.request(endpoint=..., method=..., endpoint_source=...)` context
  accepts an explicit endpoint/method. `django_execute_wrapper` is installed
  with Django's own `connection.execute_wrapper(...)`; `instrument_connection`
  wraps a PEP 249 connection and `instrument_sqlalchemy` attaches
  `before_cursor_execute` / `after_cursor_execute` / `handle_error` listeners
  (returning an unsubscribe callable). Unknown endpoints remain unattributed
  and are grouped under `(unattributed)` in reports.
- Request summary correlates observed `request.duration_ms`, summed query
  `duration_ms`, query count, redundant DB time and N+1 occurrences. DB-time
  share is computed only where durations exist; docs and report notes state
  that this is correlation, not causation, includes client/driver overhead,
  and summed DB time can overlap under concurrent queries.

### 3.5 Capture comparison (`runtime compare`)

Compares two captures endpoint-by-endpoint (observed endpoint/method is the
key) using `thresholds.latency_pct` (default 20%) and
`runtime.min_requests_for_comparison` (default 3):

- Structural signals: a queries/request change is material when
  `abs(delta) >= 0.5` AND (`abs(pct) >= 10%` or before is zero) (implemented
  in `runtime/compare.py` and covered by tests); N+1 occurrence counts are
  compared as observed.
- Timing signals: request-latency median/p95 and DB time per request are
  compared only when both sides meet the minimum request count; otherwise
  timing is `inconclusive` with a warning.
- Per-endpoint verdict: `improved`, `regressed`, `mixed`, `unchanged`,
  `inconclusive`, or `not_comparable` (endpoint only on one side).
- Overall verdict aggregates endpoint verdicts; environment mismatches
  (service, environment label, Python/platform, sample rate), unavailable
  durations, truncated captures and small samples produce warnings/notes.
- Optional `--fail-on-regression` exits `10` (existing gate exit code) for
  overall `regressed` or `mixed`.

### 3.6 Integrations (Python)

| Integration | Mechanism | Optional dependency | Test strategy |
|---|---|---|---|
| SQLAlchemy | `event.listen(engine, "before_cursor_execute"/"after_cursor_execute"/"handle_error")`; returns unsubscribe callable | yes (lazy import) | fake engine/event unit test + live SQLAlchemy/PostgreSQL integration test |
| DB-API (psycopg2-style) | Cursor/connection proxy around `execute`/`executemany`, returns proxy | none | fake DB-API tests + live psycopg2 integration test |
| Django | `connection.execute_wrapper(...)` helper; request scope via explicit context or WSGI middleware | yes (lazy import) | fake connection wrapper test + optional Django runtime test |
| WSGI | `RuntimeMiddleware(app, recorder, endpoint_resolver=None)` | none | fake WSGI app tests (route resolver, status, exceptions, templating) |
| ASGI | `ASGIRuntimeMiddleware(app, recorder, endpoint_resolver=None)` | none | fake ASGI app tests (path templating, exception propagation, optional route object) |
| Generic | `recorder.request(endpoint=..., method=...)` context manager | none | unit tests; demo uses it |

EF Core/Npgsql runtime hooks are deferred: a .NET package and process bridge
would add build/runtime dependencies unrelated to the Python CLI; the C# static
extractor remains as in 0.4.0.

### 3.7 Persistence

Additive table `runtime_captures` created with `CREATE TABLE IF NOT EXISTS` in
the existing `SQLiteStore` schema script (old databases upgrade automatically
on open). Labels can be saved from `runtime analyze --save-label LABEL` and
referenced as `stored:LABEL` in `runtime analyze --stored LABEL` or
`runtime compare`. Captures are bounded by recorder limits; storage stores the
JSON snapshot and latest analysis.

### 3.8 CLI

One new command group with two commands (avoids overlapping commands):

- `planguard runtime analyze [CAPTURE] [--stored LABEL] [--save-label LABEL]
  [--format terminal|json] [-o FILE] [--min-repetitions N]
  [--min-distinct-bindings N]`
- `planguard runtime compare BEFORE AFTER [--format terminal|json] [-o FILE]
  [--min-requests N] [--fail-on-regression]`

`BEFORE`/`AFTER` accept a JSON capture path or `stored:LABEL`. Exit codes reuse
the existing table: `0` success, `2` configuration/input problems, `8` storage
failure, `10` comparison regression when `--fail-on-regression`.

### 3.9 Demo and validation

Extend `demo/ecommerce/` with a deterministic runtime demo script using
SQLAlchemy ORM execution against the already-seeded standalone demo database:
`customer_orders_n_plus_one` (deliberate N+1 loop) versus a new
`customer_orders_batched` method (selectin load). Capture before/after files
under `.planguard/runtime/`, run `runtime analyze` and `runtime compare`, and
verify DBAPI/SQLAlchemy hooks in a live PostgreSQL integration test using an
isolated throwaway database. Timings are illustrative/local; query counts and
N+1 detection are deterministic for fixed data.

## 4. Deferred or rejected capabilities

| Capability | Decision | Reason |
|---|---|---|
| Full workload replay with captured parameters | Defer | Requires safe parameter reconstruction/synthetic generation; privacy risk; existing `workload` module can consume a future exporter |
| Auto-fix SQL/ORM patches for N+1 | Defer | ORM semantics/framework-specific; high false-edit risk; users fix in code |
| Static endpoint/call-graph inference | Defer | Fabrication risk; observed mapping meets the goal with honest provenance |
| OpenTelemetry trace import/export | Defer | Adds optional dependency and mapping decisions; JSON capture is a stable local contract |
| EF Core/Npgsql runtime instrumentation | Defer | Cross-language packaging/process boundary not justified in 0.5.0 |
| Multi-service dependency graph/shared store | Defer | Needs trace context and central aggregation; service label recorded for future work |
| Automatic git bisection / historical trends | Defer | Needs replayable workloads and retention policy; comparison includes commit metadata |
| Production proxy/packet capture | Rejected | Invasive, sensitive traffic, operationally heavy; contrary to lightweight local defaults |
| N+1 allow-list UI/configuration | Defer | Can be added later on top of classification/thresholds; documented limitation in 0.5.0 |

## 5. Compatibility, security and test plan

- **Backward compatibility**: new config section has defaults; existing configs
  without `runtime` load unchanged; new SQLite table is additive; no existing
  CLI command or exit code changes; version references move to `0.5.0`.
- **Security tests**: capture JSON must not contain supplied parameter values,
  exception messages, query strings, or full numeric path segments; recorder
  failures must not propagate; sampling/truncation bounds respected;
  unsubscribe callable removes SQLAlchemy hooks.
- **Test layers**:
  - Unit: models/recorder (privacy, sampling, bounds, concurrency/thread safety,
    failure isolation), analyzer (true N+1, constant repeats, below threshold,
    batched, low variation, DML, source consistency, truncated/sampled notes,
    endpoint aggregation/correlation, provenance), comparison verdicts
    (improved/regressed/mixed/inconclusive/unchanged/not_comparable, warnings),
    integrations (WSGI/ASGI/SQLAlchemy fake/DB-API fake/Django fake), capture
    IO, store persistence/backward-compatible schema, CLI commands/exit codes.
  - Integration (live PostgreSQL 16.11 local): DB-API and SQLAlchemy hooks
    recording real queries in isolated throwaway DB, N+1 shape with varying
    actual parameters, compare improved after batched query.
  - Optional runtime: Django `execute_wrapper` helper with Django installed
    outside the project.
  - Demo: run `runtime_demo.py` locally and record observed output; static
    consistency test in `test_demo_ecommerce.py` updated for new method/files.

## 6. Open questions / risks

- N+1 thresholds are policy choices; 0.5.0 exposes them but has no per-pattern
  allow-list. Future work: ignore rules, baseline-relative counts.
- Client-observed durations are not server execution plans; integrating
  capture with `EXPLAIN` via query fingerprints is a natural next step.
- Async concurrency can make summed query time exceed request wall time; the
  analyzer caps/notes share rather than claiming exact causality.
- Captures are metadata but still potentially sensitive (route names, source
  paths). Storage location/permissions and redaction guidance are documented;
  team sharing should treat captures as internal artifacts.
