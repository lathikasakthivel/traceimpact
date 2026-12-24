# ADR 0006: Request-scoped runtime capture and evidence-graded N+1 analysis

- **Status:** Accepted (Stage 5 / 0.5.0)
- **Date:** 2026-12-24

## Context

PlanGuard 0.4.0 measured SQL in isolated benchmarks, verified migration fixes
counterfactually and detected drift, but it could not answer "which
application endpoint executed this query, how often inside one request, and
what did the redundant work cost?". The e-commerce demo contained an N+1 ORM
loop, yet PlanGuard only extracted its SQL statically and could not count or
quantify it.

Options considered:

1. **Static inference** of loops/endpoints from source code. Cheap, but
   false-positive prone (dynamic dispatch, config-driven branches, retries) and
   impossible to quantify with observed timings. Rejected as a substitute for
   observed evidence; the existing conservative extractor stays as-is.
2. **Production proxy / packet capture and replay**. Rich traffic, but
   invasive, requires deployment changes, captures sensitive query text and
   parameters, and conflicts with local-first defaults. Rejected for 0.5.0.
3. **Hosted APM / OpenTelemetry integration**. Adds agents, backends,
   distributed-trace semantics and cross-service correlation before the
   single-process evidence loop exists. Deferred; the JSON capture contract
   leaves room for an importer/exporter later.
4. **Opt-in, in-process, request-scoped Python instrumentation** with
   privacy-preserving event storage, observed endpoint attribution, heuristic
   but evidence-graded N+1 classification, and before/after capture
   comparison. Selected.

## Decision

1. Add an opt-in runtime observation package (`planguard.runtime`) separate
   from benchmarks and baselines:
   - `RuntimeRecorder` with `contextvars` request scopes, bounds
     (`max_events`, `max_requests`), request-level sampling and failure
     isolation (internal errors are counted, never raised into the host app).
   - Integrations: SQLAlchemy engine cursor events
     (`before_cursor_execute` / `after_cursor_execute` / `handle_error`), a
     PEP 249 connection/cursor proxy, Django's `execute_wrapper`, WSGI/ASGI
     middleware, and the framework-neutral `recorder.request(...)` scope.
   - No new required dependencies; optional framework imports are lazy and live
     in the application, not in PlanGuard.
2. Capture privacy by construction:
   - SQL is stored only in normalised form (literals/placeholders replaced)
     using the shared `planguard.sql.parser` literal redaction, with a hardened
     fallback scanner when sqlglot cannot parse a statement.
   - Parameter values, query strings, credentials and error messages are never
     stored. Parameter variation is represented by an opaque per-capture
     keyed token: `HMAC-SHA256(per-capture random secret, raw SQL + canonical
     binding JSON)[:16]`. The secret is never exported, so tokens cannot be
     brute-forced offline from the capture.
   - Source locations (`file`, `line`, `function`) are opt-in
     (`capture_source`); raw URLs are reduced to templated paths; exception
     detail is reduced to the exception class name.
   - Capture JSON is local metadata; POSIX files are written owner-only on a
     best-effort basis. Captures are not uploaded anywhere.
3. `analyze_capture()` groups request-scoped events by `shape_key` (normalised
   SQL with `IN (...)` list cardinality collapsed) and classifies repeated
   executions:
   - `batched` (executemany) is never N+1;
   - fewer than `min_repetitions` executions is `below_threshold`;
   - only one distinct binding is `repeated_constant` (legitimate identical
     repeats, not N+1);
   - enough distinct bindings but variation ratio below 0.5 is
     `inconclusive_repeat`;
   - otherwise `n_plus_one`, with `high` confidence only when the variation
     ratio is >= 0.8, the statement is a successful `SELECT`, and source
     locations (when captured) agree; all other N+1 cases are `medium`.
   Only `n_plus_one` entries populate `nplusone_findings`; all classifications
   are retained in `repeated_patterns` with reasons. Quantification reports
   redundant executions (`count - 1` per occurrence) and redundant observed DB
   time (sum minus one median execution), treating one execution as inherent.
   Thresholds are policy defaults and are configurable under `runtime`.
4. Endpoint attribution is **observed only**: explicit scope endpoint,
   framework route template, or templated path; otherwise `(unattributed)`.
   `mapping_source` is `observed` or `unattributed`. Static endpoint or
   call-graph inference is deliberately not implemented. Request/DB
   correlation reports observed query counts, summed client-observed DB time
   and request latency medians/p95 as correlation, not causation.
5. `compare_captures()` compares two captures per observed endpoint:
   - structural signals (queries per request when the change is material,
     N+1 occurrences) always compare observed counts;
   - timing signals (DB time per request, request-latency median/p95) compare
     only when both sides meet `min_requests`;
   - verdicts are per endpoint (`improved`, `regressed`, `mixed`, `unchanged`,
     `inconclusive`, `not_comparable`), and the overall verdict aggregates
     them; `--fail-on-regression` maps `regressed`/`mixed` to exit `10`;
   - environment/service/platform/sampling/truncation mismatches and small
     samples are surfaced as warnings.
6. Persistence is additive: a new `runtime_captures` table created with
   `CREATE TABLE IF NOT EXISTS` when the SQLite store opens. Existing tables,
   `stats()` shape, configs without a `runtime` section and all existing CLI
   commands are unchanged. Captures are referenced by `stored:LABEL`.
7. CLI uses one new command group (`planguard runtime analyze` and
   `planguard runtime compare`) reusing existing exit codes (`0`, `2`, `8`,
   `10`) and `terminal|json` output conventions.

## Consequences

- PlanGuard can now demonstrate runtime evidence for N+1 candidates and
  endpoint-level before/after improvement using real application execution,
  while keeping all analysis local and opt-in.
- N+1 classification is heuristic: legitimate per-item loops, retries/polling
  or dynamic SQL can still be flagged unless thresholds/`min_repetitions` are
  tuned; there is no per-pattern allow-list in 0.5.0.
- Observations are client-side timings from the driver hook, not server plans
  (`EXPLAIN`); network/driver time is included and concurrent queries can
  overlap. Captures are intentionally bounded, so sampled/truncated captures
  report observed counts only and carry warnings.
- Captures remain metadata artifacts (route names, optional source paths) and
  must be handled as internal data; retention/pruning is manual, and
  cross-service/distributed traces, EF Core/Npgsql runtime hooks, OpenTelemetry
  import/export and production replay remain deferred.
