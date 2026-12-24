# Stage 5 competitive analysis: application performance intelligence

Research date: 2026-12-24. This review is based on public product
documentation, repositories and specifications read during Stage 5 research. It
is **not** a hands-on benchmark, a security audit or a feature-by-feature
verification of any competitor. Product capabilities change; verify current
documentation before making a purchasing or architecture decision. No "first",
"only" or superiority claim is made.

PlanGuard 0.4.0 covered PostgreSQL query plans, isolated benchmarks, baselines,
schema/migration impact, drift, fix composition and counterfactual verification.
Stage 5 asks a different question: **which application operation or endpoint
caused the observed database work, and what did that cost the request?**

## 1. Competitive landscape

| Tool / project | Category | Publicly documented focus relevant to Stage 5 | Not covered / limits stated or observed in public docs |
|---|---|---|---|
| **pganalyze** | Hosted PostgreSQL monitoring + advisors | Collector using `pg_stat_statements`, `auto_explain`, schema statistics; Index Advisor, Query Advisor, VACUUM Advisor; index write overhead; query tags to identify ORM calls | Hosted SaaS workflow and collector; advice is about database/query/index tuning, not local application request capture or PR-time fix verification |
| **Datadog Database Monitoring** | Hosted DBM / APM platform | Normalized query metrics tagged by `query_signature`; query samples; EXPLAIN plans; API access; service/request correlation through APM agents | Requires agent/backend; query normalization is for monitoring, not local dependency/schema-impact or verification loop |
| **New Relic APM / database monitoring** | Hosted observability | Transaction traces with database query segments and slow-query sampling; query-level metrics; stack traces when associated with a query | Requires New Relic agents/backend; not a local-first CLI or isolated benchmark/verify tool |
| **OpenTelemetry** | Instrumentation standard | Database client spans, `db.query.text` sanitization rules (default: only sanitized non-parameterized text; parameter attributes opt-in), W3C Trace Context (`traceparent`) propagation | Spec/instrumentation, not an N+1 detector, schema-impact analyzer, benchmark runner or verification gate |
| **`pg_stat_statements`** | PostgreSQL extension | Aggregates normalized statements (`queryid`, calls, timing, buffers, rows) across the server | No application request boundary, endpoint, code location, plan history or N+1-per-request view; server-wide aggregates |
| **`auto_explain`** | PostgreSQL extension | Logs plans for statements exceeding a duration threshold, optionally with `ANALYZE`/buffers | Server log output, thresholded, no application context or benchmark/verification loop |
| **RegreSQL** | Open-source SQL regression suite | Runs SQL files against PostgreSQL, compares results and EXPLAIN/plan baselines, detects sequential-scan plan changes; production-stat injection via `pg_regresql` | SQL-file-centric; not application request capture or N+1 detection; no built-in code/ORM attribution |
| **QueryDrift** | Open-source Node/TypeScript CI tool | Captures queries during tests, normalizes/fingerprints them, diffs counts against a committed baseline JSON to fail CI on N+1 regressions; describes best-effort async stack attribution; no server/account | Described as Node/TypeScript + PostgreSQL via Prisma or raw `pg`; requires test-suite execution; no request-latency/endpoint correlation or migration/plan verification |
| **pg-retest** | Open-source workload capture/replay | Captures PostgreSQL workloads from CSV logs, a proxy, RDS or other logs into a workload file; replays with session concurrency/timing; compares workloads and reports regressions | Workload simulation, not request/endpoint attribution or N+1/ORM isolation; captured workloads can include query data/parameters and require storage/sanitization decisions |
| **perf-sentinel** | Open-source polyglot trace anti-pattern detector | Documents N+1 SQL (same template, different params, repeated in one trace), redundant calls, slow SQL, fan-out and more from OpenTelemetry-style traces; bounded queues/payload settings; AGPL-3.0 | Trace-input dependent; requires existing instrumentation/traces; different license and product shape; not a PostgreSQL migration/impact/verification workflow |
| **N+1 libraries (Bullet, Prosopite, nplusone, django-zeal, django-nplus1, django-query-profiler)** | Library/development-time detectors (mostly Ruby/Python ORM ecosystems) | Hook ORM/database execution inside one process, group repeated query fingerprints/call stacks or associations, warn or raise in tests/dev; Prosopite groups by fingerprint + call stack; nplusone/zeal target Django/SQLAlchemy patterns | Framework- and language-specific; usually no persistent cross-request capture, endpoint/DB-time correlation, comparison report or link to schema/migration verification |
| **Oracle/PostgreSQL wrappers inside APM agents** | Agent instrumentation | Query interception, trace/request association, slow query sampling, stack traces | Hosted backend dependency and agent footprint; not an open local-first change-to-verification workflow |
| **pg-regression-radar / sql-regression-radar / pgbot (newer OSS tools surfaced in research)** | Niche open-source regression detectors | Vary: deploy/change-point correlation from `pg_stat_statements`, committed plan-fingerprint/timing baselines, query slowdown findings | Small/new projects; public documentation does not establish broad adoption, request-level application mapping or fix verification; treat claims as vendor/author claims |

## 2. Area-by-area findings

### 2.1 Automatic N+1 query detection and quantification

**Existing implementations.** Prosopite reports repeated query
fingerprints originating from the same call stack in Rails. Bullet tracks
association loading rather than raw SQL shapes. `nplusone` / `django-zeal` /
`django-nplus1` hook Django/SQLAlchemy ORM behaviour in development and tests.
QueryDrift tracks per-test query counts against a committed baseline and fails
CI on count jumps. perf-sentinel detects repeated SQL templates with differing
parameters within one trace (it documents a default threshold of 5+ in one
trace). General APM products associate queries with traces, but N+1 is not the
primary product framing in the public documentation reviewed.

**Limitations of the category.** Most detectors are development/test-time and
framework-specific. Several rely on ORM association metadata or call-stack
identity, which misses repeated raw SQL loops or non-association queries. Tools
that group only by SQL string miss parameter variation; tools that group only
by fingerprint can confuse repeated identical polls with N+1 unless binding
variation is checked. Quantification of *redundant database time* and the
share of an observed request is uncommon in the open-source local tools
reviewed.

**Technical feasibility for PlanGuard.** High. PlanGuard already has SQL
normalisation/fingerprinting (`sql/parser.py`), request-scoped execution can be
captured with low overhead in Python, and an opaque binding token can show
variation without storing parameter values. Database execution time is measured
by the wrapper/hook around the driver call. Limitation: client-side duration
includes network/driver overhead and does not include server planning broken
out, and concurrent queries inside one request can overlap, so summed DB time is
an upper bound/relative measure rather than exact wall-clock attribution.

**Decision: implement now (request-scoped, evidence-graded, privacy-preserving).**
PlanGuard reports observed candidates with confidence and evidence, excludes
constant/batched repeats, quantifies executions and time, and compares captures
before/after a fix.

### 2.2 Runtime query attribution to application requests

**Existing implementations.** New Relic transaction traces attach database
segments and slow queries to transactions; Datadog DBM samples and APM agents
associate query activity with services/hosts; pganalyze documents query tags to
surface ORM-originated queries; OpenTelemetry defines database client spans
that carry sanitized query text and can be correlated with parent request spans
via context propagation (W3C `traceparent` across services).

**Limitations / integration requirements.** These systems require an agent,
SDK or backend and are strongest when an organization already standardizes on
that observability stack. Generic SQL comment tagging requires ORM/driver
support and careful cardinality control. Distributed traces require context
propagation and an OTel-compatible backend for cross-service views.

**Technical feasibility for PlanGuard.** High for Python process-local
instrumentation using SQLAlchemy engine events, Django's
`connection.execute_wrapper`, and a generic DB-API cursor proxy. Request
context can use `contextvars` and framework-neutral context managers plus WSGI
and ASGI middleware. **Decision: implement now** for Python; **defer** native
EF Core/Npgsql runtime instrumentation, OpenTelemetry export, and distributed
context ingestion (no extra runtime dependencies; clean extension point).

### 2.3 Query-to-API endpoint mapping

**Existing implementations.** APM transaction traces display queries under
the request/route that triggered them (New Relic, Datadog). perf-sentinel
derives endpoint-level findings from trace spans. OpenTelemetry HTTP and
database spans can be joined by trace/span hierarchy in a backend.

**Limitations.** Mapping is only as good as request instrumentation and route
naming; raw URL paths can contain identifiers or PII; framework route templates
are often available only inside the framework request context. Static inference
from code can easily fabricate links.

**Technical feasibility for PlanGuard.** Medium-high. Observed mapping from
request scopes/middleware is straightforward. Framework route templates are
available reliably in-app (e.g. an explicit endpoint passed to the request
`RuntimeRecorder.request(...)` scope,
or an app-level resolver); generic WSGI/ASGI middleware may only see a path and
must template volatile segments. **Decision: implement observed mapping only**
with explicit provenance (`framework_route`, `path_template`, `explicit`,
`unattributed`), templating volatile path segments, no static/fabricated
endpoint inference in 0.5.0. **Defer** automatic AST-based endpoint inference.

### 2.4 Distributed request and database performance correlation

**Existing implementations.** APM platforms correlate services via trace
context. OpenTelemetry's W3C Trace Context propagator carries
`traceparent`/`tracestate` across HTTP/RPC boundaries. Datadog/New Relic
provide request latency, database time and query counts in hosted UIs.

**Limitations.** Distributed correlation needs instrumented boundaries and a
trace backend; clocks, async overlapping queries and sampling complicate causal
claims. Hosted products are not local-first.

**Technical feasibility for PlanGuard.** Medium for single-process
request-to-database correlation (implement now). Cross-service correlation
requires either an OTel export/import path or a capture exchange format plus
trace IDs; out of scope for the local 0.5.0 slice. **Decision: implement
single-process correlation** with an explicit "correlation, not causation"
caveat and observed-time-only ratios. **Defer** distributed trace ingestion and
clock-skew handling.

### 2.5 Production workload capture and privacy-preserving replay

**Existing implementations.** `pg_stat_statements` aggregates normalized
server-side queries and timings. `auto_explain` logs plans above a threshold.
pg-retest captures full workloads (SQL plus protocol/ID information) through
logs/proxies and replays them with concurrency and timing; its documentation
itself notes replay is a high-fidelity approximation and not guaranteed
byte-identical. RegreSQL uses reproducible database snapshots and plan/result
baselines. OpenTelemetry guidance recommends sanitizing non-parameterized
`db.query.text` and opt-in parameter attributes; Datadog documents normalized
queries with parameters obfuscated.

**Limitations.** Server-side aggregation loses the application request, code
location and per-request repetition pattern. Full replay tooling can capture
literal SQL/parameters and requires sanitization and storage controls. The
planning effort for safe synthetic parameter generation and deterministic
replay is large.

**Technical feasibility for PlanGuard.** Medium-high for safe metadata capture;
high risk/complexity for full replay. **Decision: implement now** privacy-
preserving application-side capture: normalized SQL only (no literals), no raw
parameter values, HMAC-derived opaque binding tokens (secret not exported),
exception class names only, templated paths, bounded memory, opt-in
instrumentation, optional request-level sampling. **Defer** parameter
reconstruction/replay, workload file format interchange and production proxy
capture; document how a future exporter could feed the existing `workload`
module without weakening defaults.

### 2.6 Automatic regression identification across Git commits

**Existing implementations.** QueryDrift commits a baseline JSON and diffs
per-test counts; RegreSQL commits expected outputs/plan baselines; newer OSS
projects correlate `pg_stat_statements` shifts with deploys or committed plan
fingerprints. PlanGuard 0.4.0 already provides commit metadata, baselines,
impact attribution, gate checks and isolated fix verification.

**Limitations.** Bisecting historical commits requires running each checkout
against reproducible data and a stable environment; noise and environment drift
can easily produce false positives. Small/new tools' claims were not
independently validated here.

**Technical feasibility for PlanGuard.** High for attaching git commit/branch
metadata to runtime captures and comparing before/after captures with sample
sufficiency and environment warnings. Medium for automated commit bisection.
**Decision: implement comparison + metadata now; defer automatic bisection**
and long-term runtime history/trend storage until baseline retention and
workload replay exist.

### 2.7 Multi-service architecture

**Existing implementations.** pganalyze clusters/replicas; Datadog/New Relic
service maps and distributed traces; OpenTelemetry context propagation;
pg-retest preserves concurrent sessions.

**Limitations.** A service graph requires shared trace context and a central
store; local single-user flows rarely justify it.

**Technical feasibility for PlanGuard.** Low for full service graphs at this
stage; high cost/low immediate value versus the core loop. **Decision: record a
`service` label in capture metadata** and warn when comparing captures from
different services/environments; **defer** cross-service dependency maps and
shared PostgreSQL metadata store.

## 3. Overlap, genuine gaps and differentiators

**Overlap (acknowledged):**

- Normalised query fingerprints and DB-time aggregation overlap with
  `pg_stat_statements`, APM agents and Datadog's normalized query metrics.
- N+1 detection overlaps with Prosopite/QueryDrift/perf-sentinel/ORM libraries.
- Request-to-query trace association overlaps with APM products and
  OpenTelemetry instrumentation.
- Workload capture overlaps conceptually with pg-retest/RegreSQL (but PlanGuard
  0.5.0 captures safe metadata, not a full replayable workload).

**Credible PlanGuard differentiators (narrow, evidence-based):**

1. **Local-first, no account:** runtime capture is a JSON file plus local
   SQLite metadata; no collector daemon, hosted account or network call.
2. **Integrated change-to-verification loop:** the same runtime capture can be
   compared before/after a fix alongside PlanGuard's existing benchmark,
   schema-impact, drift and isolated verify commands.
3. **Privacy-conservative defaults in an app-side tool:** normalized SQL only,
   no parameters, opaque binding tokens with a non-exported per-capture secret,
   exception type only, templated paths, bounded capture, explicit thresholds.
4. **Explicit evidence grading:** N+1 findings carry confidence, execution and
   binding counts, redundant-time estimate, source location (when enabled),
   and observed endpoint provenance; repeated constant/batched patterns are
   separated rather than silently treated as N+1.
5. **Statistical honesty in comparison:** insufficient samples, truncated
   captures and mismatched environments produce `inconclusive` or warnings
   instead of confident verdicts.

We make no claim that these features are unique in the market. APM products
and specialized tools cover parts of this space; PlanGuard's value is their
combination in a small open-source, local PostgreSQL engineering workflow.

## 4. Adoption barriers

- Runtime instrumentation requires an explicit code change in the application
  (middleware/hook) and restart; no magic zero-touch capture.
- Python-only runtime integrations in 0.5.0; other languages can still use the
  JSON capture schema or wait for deferred integrations.
- Captures are only as representative as the exercised requests; sampling and
  test workloads can bias results.
- Client-observed DB time includes driver/network overhead and does not split
  planning/execution or lock waits.
- N+1 detection is heuristic: legitimate per-item queries, polling and
  dynamically generated SQL can require threshold tuning or allow-listing
  (not implemented in 0.5.0).
- Developers must not commit captures that contain sensitive endpoint names or
  source paths; defaults reduce but do not eliminate metadata sensitivity.

## 5. Decision summary

| Area | Decision for 0.5.0 | Reason |
|---|---|---|
| Request-scoped runtime instrumentation (Python) | **Implement** | Fits existing architecture, testable locally, no new required dependencies |
| N+1 detection with confidence/quantification | **Implement** | Core differentiator; reuses parser fingerprinting; measurable |
| Observed endpoint mapping + DB/request correlation | **Implement** | Answers "which operation" with honest provenance/caveats |
| Before/after runtime capture comparison | **Implement** | Completes change-to-verification loop; reuses thresholds/config |
| Local persistence of runtime captures | **Implement (additive table)** | Enables `stored:` labels and local-first workflow |
| Privacy-preserving capture defaults | **Implement** | Necessary precondition for adoption |
| EF Core/Npgsql runtime integration | **Defer** | Needs .NET package/process; no Python runtime bridge justified now |
| OpenTelemetry import/export | **Defer** | Adds dependency and semantics; JSON schema is a stable base |
| Distributed trace ingestion/multi-service graph | **Defer** | Requires shared context/backend; low value for local loop |
| Full workload replay/synthetic parameters | **Defer** | High privacy/reproducibility risk; existing `workload` module can be extended later |
| Automatic git bisection/runtime history | **Defer** | Requires replayable workload + retention policy; metadata/comparison shipped |
| Static endpoint inference | **Defer** | High fabrication risk; observed mapping is sufficient |
| Production proxy capture | **Reject for now** | Operationally invasive, sensitive traffic; not local-first lightweight |

## 6. Sources consulted (accessed 2026-12-24)

- pganalyze Index Advisor, Indexing Engine, Query Advisor, advisor insights:
  <https://pganalyze.com/docs/index-advisor/getting-started>,
  <https://pganalyze.com/docs/indexing-engine>,
  <https://pganalyze.com/docs/query-advisor/insights>
- Datadog Database Monitoring (query metrics/samples, data collected,
  normalization, explain plans):
  <https://docs.datadoghq.com/database_monitoring/query_metrics.md>,
  <https://docs.datadoghq.com/database_monitoring/query_samples.md>,
  <https://docs.datadoghq.com/database_monitoring/data_collected.md>
- New Relic slow queries / transaction traces / database monitoring:
  <https://docs.newrelic.com/docs/apm/apm-ui-pages/monitoring/view-slow-query-details>,
  <https://docs.newrelic.com/docs/apm/transactions/transaction-traces/transaction-traces-database-queries-page>
- OpenTelemetry database semantic conventions and sanitization:
  <https://opentelemetry.io/docs/specs/semconv/db/database-spans>,
  <https://opentelemetry.io/docs/specs/semconv/db/sql>
- OpenTelemetry context propagation / W3C Trace Context:
  <https://opentelemetry.io/docs/concepts/context-propagation>,
  <https://w3.org/TR/trace-context-2/>
- PostgreSQL `pg_stat_statements` and `auto_explain`:
  <https://www.postgresql.org/docs/current/pgstatstatements.html>,
  <https://www.postgresql.org/docs/current/auto-explain.html>
- RegreSQL: <https://github.com/boringSQL/regresql>,
  <https://boringsql.com/products/regresql>
- QueryDrift: <https://github.com/AALXX/QueryDrift>
- pg-retest: <https://github.com/pg-retest/pg-retest>,
  <https://github.com/pg-retest/pg-retest/blob/main/docs/replay-accuracy.md>
- perf-sentinel: <https://github.com/robintra/perf-sentinel>,
  <https://perf-sentinel.dev/docs/INSTRUMENTATION>
- N+1 detection libraries: <https://github.com/charkost/prosopite>,
  <https://github.com/flyerhzm/bullet>,
  <https://github.com/jmcarp/nplusone>,
  <https://github.com/taobojlen/django-zeal>,
  <https://github.com/oliverhaas/django-nplus1>
- SQLAlchemy cursor execution events:
  <https://docs.sqlalchemy.org/en/20/core/events.html>
- Django database instrumentation (`connection.execute_wrapper`):
  <https://docs.djangoproject.com/en/6.1/topics/db/instrumentation/>
- EF Core interceptors and diagnostic listeners:
  <https://learn.microsoft.com/en-us/ef/core/logging-events-diagnostics/interceptors>,
  <https://learn.microsoft.com/en-us/ef/core/logging-events-diagnostics/diagnostic-listeners>
