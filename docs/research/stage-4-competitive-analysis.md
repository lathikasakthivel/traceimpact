# Stage 4 Competitive Analysis: PostgreSQL Performance and Migration Tools

Status: evidence-based overview derived from public product/project
documentation and local PlanGuard Stage 3/4 implementation as of 2026. No
head-to-head benchmark of the tools below was executed for this document, and
no claim of being "first" or "only" is made. Product capabilities change;
verify current features and licensing against each project's documentation
before procurement or adoption.

## Scope and method

- Consider tools that overlap with one or more PlanGuard workflows:
  execution-plan analysis, production/workload monitoring, SQL regression
  testing, schema/query drift and migration risk, hypothetical indexes, or
  schema-migration execution.
- For each tool, record its primary role, the concrete overlap with PlanGuard,
  where PlanGuard does *not* compete, and what PlanGuard can credibly offer as
  a differentiator.
- Treat PlanGuard's own capabilities as limited to what is implemented and
  evidenced in this repository (unit/integration tests, local runtime probes
  and docs), with unverified areas listed explicitly.

## Tools considered

### Plan analysis and visualisation

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **pgMustard** (commercial desktop/web tool) | Human-friendly analysis of PostgreSQL `EXPLAIN (ANALYZE, BUFFERS)` plans: highlights expensive operators, ratios and suggestions | Reads and explains execution plans; flags costly nodes and suggests indexes | pgMustard is a dedicated interactive plan explorer with a mature visual UX; PlanGuard is CLI/CI-first and adds baselines, statistical timing/buffer comparisons, migration/code attribution and isolated fix verification. PlanGuard's plan explanations are rule-based and less interactive. |
| **PostgreSQL `EXPLAIN` / explain.depesz / PEV2** | Built-in and web visualisers for a single plan | Plan inspection and diagnostics | Visualisers show one plan; PlanGuard stores baselines, compares two plans structurally and gates on evidence. PlanGuard relies on `EXPLAIN (ANALYZE, BUFFERS)` and does not replace deep manual plan reading. |
| **pgMustard-style plan advice vs. PlanGuard** | Single-plan advice | Operator costs, scans, joins | PlanGuard's `analysis/plan_diff.py` and `diagnostics.py` are deterministic rules; it does not claim as broad an operator-cost advice catalogue as dedicated plan tools. |

### Monitoring and workload insight

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **pganalyze** (hosted service plus open-source collector components) | Continuous PostgreSQL monitoring, query/plan insight, index advice, integrations | Query performance insight, index recommendations, plan inspection | pganalyze monitors live production traffic continuously via an agent/collector and a hosted service. PlanGuard intentionally runs locally in pre-merge/CI workflows without an account, agent or telemetry. PlanGuard does not replace production monitoring. |
| **PoWA** (PostgreSQL Workload Analyzer) | Collects and analyzes live workload statistics (`pg_stat_statements`, wait events, etc.) with an extension/UI stack | Identifying expensive queries and workload changes over time | PoWA requires a running collector/extension stack on the observed server and continuous traffic. PlanGuard profiles `pg_stat_statements` on demand (`workload profile`/`replay`) and benchmarks explicit versioned workloads in isolation. PoWA is stronger for continuous server observability. |
| **`pg_stat_statements` dashboards** | Aggregate live query statistics | Workload discovery | PlanGuard consumes `pg_stat_statements` as an optional input, then adds deterministic seeded benchmarks, baselines and gates. |

### SQL regression testing and query drift/linting

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **RegreSQL** | Regression test runner for SQL queries against fixture databases (results and plans/timings as configured) | Detect changes in SQL query behaviour/performance across versions | RegreSQL focuses on fixture-driven SQL test suites. PlanGuard adds production-like isolated benchmarking with warm-up/profiles/cache policy, statistical confidence/uncertainty, plan-aware scoring, baselines/labels, migration/code change attribution and counterfactual fix verification. RegreSQL may have capabilities PlanGuard lacks; check its docs for current features. |
| **QueryDrift** (project capabilities vary by version) | Detects SQL/query or schema drift in development and migration workflows | Query/schema change awareness | PlanGuard measures real plans/timings in isolated databases, compares against stored baselines and ties changes to affected queries with migration parsing and source attribution. PlanGuard does not claim feature parity with a dedicated query-lint/drift product and does not edit queries automatically. |
| **SQLFluff and similar SQL linters** | Static style/semantic linting of SQL | Catch risky or non-standard SQL statically | PlanGuard's SQL anti-pattern rules (`sql/patterns.py`) are plan/performance-oriented; it adds measured outcomes. PlanGuard is not a style linter. |

### Hypothetical indexes

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **HypoPG** | PostgreSQL extension for hypothetical indexes without physical builds | What-if index analysis | HypoPG is a building block. PlanGuard optionally drives it (`--hypopg`) for read-cost verification, but degrades to heuristics when absent and adds workload evidence, redundancy checks, write-cost/storage estimates and isolated verification. HypoPG's own optimizer-cost results remain the authority for what-if plans. |

### Migration tooling and schema-change safety

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **Alembic / Django migrations** | Generate and apply application schema migrations | Migration history as input | PlanGuard does not replace migration frameworks. It statically parses migration SQL (including common PostgreSQL advanced DDL), attributes changes to queries, surfaces uncertainty/dynamic guards, and never applies migrations to external targets automatically. |
| **Flyway / Liquibase / Sqitch** | Versioned migration application, checksums/ordering | Ordered migration history | Same complementary relationship; PlanGuard models what a migration does to query performance and schema drift, it does not manage deployment state. |
| **Squawk / migration linters** | Static PostgreSQL migration safety linting (locks, rewrites, unsafe DDL) | DDL lock/rewrite risk flags | PlanGuard includes a static DDL lock/rewrite classifier, an empirical isolated lock-contention probe and migration-to-query impact attribution. Dedicated linters may have broader rule catalogues; PlanGuard combines risk flags with benchmarked query impact and counterfactual verification. |

### Benchmarking and documentation-layer tools

| Tool | Primary role | Overlap with PlanGuard | Where PlanGuard is different / weaker |
|---|---|---|---|
| **pgbench and custom SQL benchmark scripts** | Execute repeatable SQL workloads; pgbench reports throughput/latency | Isolated PostgreSQL benchmarking | pgbench is battle-tested for durable write workloads and protocol-level benchmarks. PlanGuard measures rollback-only query plans/timings with per-query statistics, buffers, plan diagnostics and baselines; PlanGuard's rollback approach is not a faithful write-workload generator and it does not replace pgbench for connection-heavy throughput testing. |
| **PostgreSQL auto_explain / built-in observability** | Server-side plan logging and statistics | Data sources for plans and workloads | Primitives, not a CI policy/comparison workflow. |

## Overlap summary

1. **Plan explanation:** pgMustard and plan visualisers are dedicated, mature
   interactive explorers. PlanGuard offers rule-based diagnostics and
   structural plan diffs tied to baselines and CI rather than a richer plan UI.
2. **Production monitoring:** pganalyze and PoWA are far stronger for
   continuous live-system observability because that is their core product.
   PlanGuard deliberately does not collect production telemetry and does not
   claim to replace them.
3. **SQL regression suites:** RegreSQL overlaps on fixture-driven SQL testing;
   PlanGuard's emphasis is statistical query/workload regression detection in
   isolated PostgreSQL environments, integrated with schema/migration impact.
4. **Query drift/linting:** QueryDrift/SQL linters overlap on static change
   awareness; PlanGuard connects changes to measured plans and fix verification
   rather than providing broad lint rule catalogues.
5. **Index what-if:** HypoPG is the underlying capability; PlanGuard composes
   it with workload evidence, write/storage estimates and safe isolated
   verification when available.
6. **Migration safety:** migration frameworks manage deployment; dedicated
   migration linters query for unsafe DDL. PlanGuard complements them with
   query-impact attribution, schema catalog drift and an empirical lock probe.

## PlanGuard's practical differentiators (with evidence status)

These are the areas where PlanGuard currently has implemented functionality;
each is bounded by the limitations below.

1. **Local-first, account-free workflow** — SQLite metadata store, local
   reports and optional publishing only when CI tokens are explicitly present.
   *Implemented and unit-tested; local Windows/PostgreSQL 16.11 validation.*
2. **One connected pre-merge loop** — `scan`/`init` discovery, isolated
   benchmark/baselines, statistical gate, migration impact/drift,
   fix-candidate composition and isolated before/after verification. Each piece
   exists as a CLI command and library API; integration across tools is the
   differentiator rather than any single algorithm.
3. **Conservative, source-attributed ORM extraction** — reconstructs
   representative SQL for common SQLAlchemy/Django/EF Core read patterns and
   refuses ambiguous constructs. *Unit-tested; SQLAlchemy 2.0.38 and optional
   Django 6.0.11 runtime-compile comparisons plus an EF Core 10 probe were run
   locally, not across all framework versions.*
4. **Explicit schema-modeling uncertainty** — migrations are parsed without
   execution; confirmed columns are separated from inferred columns; dynamic/
   conditional procedural SQL and unparseable statements are surfaced as notes;
   drift reports list notes. *Unit-tested with realistic history fixtures and
   local PostgreSQL 16.11 introspection/drift integration tests.*
5. **Benchmark reproducibility and uncertainty** — named sampling profiles,
   warm/cold session cache policy recorded on runs, environment metadata,
   comparability checks, noise/variability and sample-sufficiency reporting,
   confidence intervals and plan-vs-timing separation. *Unit-tested and
   integration-tested locally; shared-buffer/OS-cache coldness is explicitly
   not claimed.*
6. **Safety defaults** — scratch/docker isolation, no mutation of non-isolated
   targets without explicit opt-in, reversible-only external index fixes,
   isolated lock probing and no automatic migration execution.

## Adoption barriers and honest limitations

- **Early-stage project (`0.4.0`, alpha)** with a much smaller ecosystem,
  user base and integration surface than established monitoring vendors or
  migration frameworks. No third-party audit or published production case
  studies exist.
- **PostgreSQL-only adapter.** `PlanIR`/`DatabaseAdapter` are designed for
  extension, but only PostgreSQL ships; there is no MySQL/SQL Server support.
- **Measurement environment sensitivity.** Laptop and shared-runner timings
  vary; `cold` cache mode resets the session (`DISCARD ALL`), not PostgreSQL
  shared buffers or the OS page cache. Statistical confidence cannot fix an
  uncontrolled environment or too-small sample; PlanGuard surfaces uncertainty
  rather than guaranteeing identical numbers.
- **Static analysis limits.** ORM reconstruction is representative, not a full
  compiler, and only Python/C# sources are scanned. Migration modeling covers
  common PostgreSQL DDL; procedural/dynamic SQL is annotated rather than
  executed/expanded. Drift compares a modelled subset of schema objects.
- **No continuous production capture or hosted dashboard.** Workload profiling
  is on-demand `pg_stat_statements` and replay, not monitoring. No team-shared
  metadata store or UI yet.
- **Verification coverage.** Docker isolation, HypoPG verification, live
  GitHub/GitLab publishing, PyPI release workflows and non-Windows / non-3.13
  environments were not locally executable in the implementation environment;
  they rely on unit tests/CI definitions and remain in the deferred acceptance
  checklist.
- **Write workloads.** Benchmark queries run in rolled-back transactions;
  PlanGuard does not faithfully model production write mixes or open-loop
  arrival rates.

## Sources consulted

Public project documentation and general product descriptions for:
PostgreSQL `EXPLAIN`/`EXPLAIN ANALYZE`, `pg_stat_statements`, HypoPG, pgMustard,
pganalyze, PoWA, RegreSQL, QueryDrift, SQLFluff, Alembic, Flyway, Liquibase,
Sqitch, Squawk and pgbench; plus PlanGuard Stage 1–4 source, tests and
`docs/project-status.md` for PlanGuard's own claims. Exact feature matrices,
pricing and licensing should be re-checked against upstream documentation at
adoption time.
