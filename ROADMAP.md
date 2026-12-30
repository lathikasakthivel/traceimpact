# Roadmap

TraceImpact (formerly PlanGuard) 0.5.0 delivers Stage 5 "application performance
intelligence" on top of 0.4.0: opt-in request-scoped Python runtime capture (SQLAlchemy events,
DB-API proxy, Django `execute_wrapper`, WSGI/ASGI middleware), observed
query-to-endpoint attribution, evidence-graded N+1 detection and
quantification, request/DB correlation, before/after runtime capture
comparison, additive SQLite runtime-capture storage, `runtime analyze` /
`runtime compare` commands and an e-commerce runtime demo. Research and
feasibility reviews (`docs/research/stage-5-*.md`) and the implementation
report (`docs/stage-5-implementation-report.md`) record selection, deferred
features and limitations.

TraceImpact 0.4.0 delivered Stage 4: validated conservative ORM extraction with
runtime evidence, advanced PostgreSQL schema/dependency modeling with surfaced
uncertainty, reproducible benchmark profiles and environment metadata,
statistical uncertainty/comparability handling, first-run onboarding/diagnostics,
a deterministic e-commerce demo with raw SQL and SQLAlchemy ORM queries,
contributor docs/templates/ADRs and an updated competitive analysis.

See [CONTRIBUTING.md](CONTRIBUTING.md) for good-first-issues and future
extension points, [docs/project-status.md](docs/project-status.md) for the
implemented/deferred inventory, and
[docs/release/0.5.0-acceptance-report.md](docs/release/0.5.0-acceptance-report.md),
[docs/brand/traceimpact-migration-report.md](docs/brand/traceimpact-migration-report.md)
and [docs/release/0.5.0-external-validation-report.md](docs/release/0.5.0-external-validation-report.md)
for local acceptance evidence, the rename/compatibility migration, documented
limitations and the remaining external release checks
(Docker/HypoPG/live CI/PyPI). This remains an alpha release and is not a
production-readiness claim.

TraceImpact 0.3.0 delivered the Stage 3 loop for PostgreSQL on top of 0.2.0:
capture plans, benchmark in isolation, version baselines, detect and explain
regressions, advise and test indexes, attribute queries to code (including ORM
builder reconstruction and C#), profile/replay workload, gate CI, discover
projects, attribute code/SQL/schema changes to affected queries (including
dynamic/conditional migration analysis), compare migrations with live schemas
or isolated replays for drift, compose and verify candidate fixes counterfactually
with lock/throughput awareness, and publish PR-aware check results to GitHub or
GitLab. This roadmap describes where the architecture is meant to go next. It
is direction, not a commitment to dates.

For what already exists and what is deliberately deferred in 0.3.0, see
[docs/project-status.md](docs/project-status.md).

---

## Near term (stabilisation)

- **Final acceptance testing and hardening** – execute the handoff checklist
  (Docker isolation, HypoPG, GitHub Check/PR publishing, GitLab runner, PyPI
  trusted publishing/release workflow, PostgreSQL 13–16, Python 3.10–3.13),
  fix findings, publish the first stable release.
- **Contributor roadmap (good first issues)** –
  - add SQL anti-pattern rules (`sql/patterns.py`) and plan diagnostics
    (`analysis/diagnostics.py`) with unit tests and docs rows;
  - extend conservative ORM patterns with fixtures plus refusals, and record
    runtime evidence where a framework is available;
  - add advanced DDL fixture coverage in `tests/fixtures/migrations/history/`
    and `impact/catalog.py` normalization;
  - improve onboarding error hints and platform-specific docs
    (`discovery.py`, `docs/cli.md`);
  - split `cli/commands/core.py` gate/report helpers and share prepared-
    database lifecycle helpers between benchmarking and verification;
  - enable `ruff`/`mypy` in CI once the current baseline is clean.
- **Stage 4/5 deferred depth** — N+1 classification thresholds are configurable
  but there is no per-pattern allow-list, automatic SQL/ORM patch generation,
  static endpoint inference or production-traffic replay with captured
  parameters; EF Core/Npgsql runtime instrumentation, OpenTelemetry
  import/export, distributed traces/multi-service correlation, shared/team
  metadata stores and additional CI providers remain future work. Looser
  SQLAlchemy/Django/EF Core coverage only with explicit refusals preserved.
- **Packaging** — the PyPI trusted-publishing workflow (`release.yml`), wheel/
  sdist metadata and clean-install smoke matrix are implemented in 0.3.0 and
  pending a real tag/publish run; signed wheels, container image and
  Homebrew/Scoop convenience remain future work.
- **CI providers** — GitLab commit-status/MR-note publishing is delivered in
  0.3.0; Azure DevOps, Bitbucket and Jenkins examples plus a baseline refresh
  workflow on main remain future work.
- **Refactoring** — split the gate/report logic out of `cli/commands/core.py`
  and the isolation/seeding lifecycle out of `benchmark/orchestrator.py`;
  share prepared-database lifecycle helpers with `impact/verify.py`; widen
  adapter capability protocols; enable `ruff`/`mypy` in CI.
- **Baseline lifecycle** — retention/pruning policies, `baseline diff`,
  comparison history and trend views.
- **Change-impact depth** — live introspection/drift detection, guarded
  dynamic/conditional migration analysis and multi-fix composition are
  delivered in 0.3.0; AST-based DDL modeling for expressions/partial indexes,
  complex renames and automatic migration patch suggestions remain future work.

## Workload intelligence

- **Bind-parameter sampling** — reconstruct `$1`-parameterised statements from
  `pg_stat_statements` + schema statistics (or optional `pg_stat_statements`
  query-id sampling) so real production traffic can be replayed, not just
  literal queries.
- **Read/write workload models** — replay mixes with configurable read/write
  ratios, arrival rates (open-loop) and think time; capture write amplification
  and lock contention; report per-table read/write heatmaps.
- **Workload-to-query attribution** — link profiled traffic to query files,
  baselines and application code; surface "hot queries with no benchmark
  coverage".
- **Workload drift detection** — compare workload profiles over time (calls,
  total time, buffer shares) alongside per-query regressions.

## Write-cost-aware index analysis

- **Richer candidate space** — partial indexes, expression indexes, covering
  `INCLUDE` columns, opclasses/collations, BRIN/hash for append-only or
  equality-heavy columns.
- **Empirical write-cost modelling** — synthetic INSERT/UPDATE/DELETE
  microbenchmarks per candidate (not only a single `--write-sql` statement),
  storage growth, HOT-update impact and vacuum/bloat considerations; combine
  read benefit and write overhead into a single recommendation confidence.
- **Index-only scan and visibility awareness** — model heap fetches, VM
  fraction and `ANALYZE` freshness when estimating benefit.
- **HypoPG-first verification** — run every candidate through hypothetical
  indexes when available, with graceful heuristics otherwise; explain why a
  candidate was rejected (cost, coverage, method mismatch).
- **Redundancy and consolidation** — recommend replacing several overlapping
  indexes with one composite index, and estimate the write savings of dropping
  redundant ones.

## Code-to-query attribution and performance causality

- **Multi-language extraction** — JavaScript/TypeScript (Prisma, Knex,
  TypeORM, raw SQL), Go (`database/sql`, sqlx, GORM), Java (JPA, jOOQ,
  MyBatis), Ruby (ActiveRecord), plus SQL-in-string templates and deeper ORM
  query builders. (0.3.0 adds C#/EF Core extraction and SQLAlchemy/Django/EF
  Core builder reconstruction for common patterns; static framework detection
  covers more ecosystems, and migration/SQL/code diff attribution is delivered
  through `impact`/`check`.)
- **Commit bisecting** — when a gate fails, automatically locate the commit
  that introduced the regression by benchmarking checkouts in isolation.
- **Causal explanations** — richer root-cause taxonomy (statistics staleness,
  data skew, parameter sniffing, bloat, type casts, join-order flips) with
  evidence-backed suggestions and links to the operator attribution.
- **Verification depth** — multi-fix composition, static DDL lock/rewrite
  analysis, an empirical lock probe and throughput-aware concurrency probes are
  delivered in 0.3.0; production-like write mixes, open-loop arrival models and
  deadlock analysis remain future work.

## Database extensibility

- **MySQL/MariaDB adapter** — `EXPLAIN FORMAT=JSON`/`ANALYZE`, buffer and
  timing fields, information_schema introspection, isolation provider.
- **SQLite/embedded adapters** — for lightweight workloads and tests.
- **PlanIR normalisation layer** — map engine-specific operators into shared
  logical concepts (scan, join, aggregate, sort) so diagnostics, plan diff and
  regression scoring apply across engines, while keeping engine-specific
  details in `extra`.
- **Adapter capability negotiation** — declare which features an adapter
  supports (buffers, hypothetical indexes, workload stats) so the CLI degrades
  gracefully instead of assuming PostgreSQL.

## Team and platform features (optional, still local-first)

- **PostgreSQL metadata store** — a shared `metadata.store: postgres` backend
  mirroring `SQLiteStore` for teams that want one baseline history across
  machines, while SQLite remains the zero-config default.
- **Report enrichment** — charts (latency/buffer/score trends), baseline
  comparison history, and export to common observability formats.
- **API maturity** — optional authentication, pagination, OpenAPI examples and
  a small local UI for browsing baselines, runs and comparisons.
- **Ecosystem integrations** — GitHub App/bot (optional), GitLab merge-request
  widget, pre-commit hook for schema/query linting, Terraform/Ansible hooks
  that run `traceimpact gate`/`check` on migration PRs. (GitHub Checks + PR
  comment publishing is delivered in 0.2.0 `check` mode; GitLab commit statuses
  and MR notes are delivered in 0.3.0.)
- **Extensible rule packs** — user-defined diagnostic thresholds/rules and
  organisation-specific regression policies in `traceimpact.yml`.

---

## Guiding principles for everything above

1. **Local-first by default** — any team/hosted capability must be optional;
   nothing leaves the machine unless explicitly configured.
2. **Evidence over intuition** — new analyses must expose their evidence
   (metrics, statistics, plan nodes) and avoid false alarms.
3. **Safe by default** — never mutate a non-isolated target; rollback-only
   measurement stays rollback-only.
4. **PostgreSQL-first, database-extensible** — new intelligence goes through
   `PlanIR` and the adapter interface, not PostgreSQL-only shortcuts in the
   analysis layer.
5. **No mocks in the product** — real databases, real plans, real timings.
