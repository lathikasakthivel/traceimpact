# Roadmap

PlanGuard 0.2.0 delivers the end-to-end loop for PostgreSQL: capture plans,
benchmark in isolation, version baselines, detect and explain regressions,
advise and test indexes, attribute queries to code, profile/replay workload,
gate CI, discover projects, attribute code/SQL/schema changes to affected
queries, verify candidate fixes counterfactually and publish PR-aware check
results. This roadmap describes where the architecture is meant to go next. It
is direction, not a commitment to dates.

For what already exists and what is deliberately deferred in 0.2.0, see
[docs/project-status.md](docs/project-status.md).

---

## Near term (stabilisation)

- **Final acceptance testing and hardening** — execute the handoff checklist
  (Docker isolation, HypoPG, GitHub Check/PR publishing and GitLab/other
  runners, PostgreSQL 13–16, Python 3.10–3.13), fix findings, publish the first
  stable release.
- **Packaging** — PyPI release, signed wheels, container image, Homebrew/Scoop
  convenience; CI installs switch from git URLs to versioned packages.
- **CI providers** — GitLab merge-request publishing provider, Azure DevOps,
  Bitbucket and Jenkins examples; baseline refresh workflow on main.
- **Refactoring** — split the gate/report logic out of `cli/commands/core.py`
  and the isolation/seeding lifecycle out of `benchmark/orchestrator.py`;
  share prepared-database lifecycle helpers with `impact/verify.py`; widen
  adapter capability protocols; enable `ruff`/`mypy` in CI.
- **Baseline lifecycle** — retention/pruning policies, `baseline diff`,
  comparison history and trend views.
- **Change-impact depth** — live-database schema introspection/drift detection,
  AST-based DDL modeling (dynamic/conditional migrations, expressions/partial
  indexes), multi-fix composition and automatic migration patch suggestions.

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
  MyBatis), Ruby (ActiveRecord), plus SQL-in-string templates and ORM query
  builders reconstructed to SQL. (0.2.0 covers Python extraction and static
  framework detection for more ecosystems; migration/SQL/code diff attribution
  is delivered through `impact`/`check`.)
- **Commit bisecting** — when a gate fails, automatically locate the commit
  that introduced the regression by benchmarking checkouts in isolation.
- **Causal explanations** — richer root-cause taxonomy (statistics staleness,
  data skew, parameter sniffing, bloat, type casts, join-order flips) with
  evidence-backed suggestions and links to the operator attribution.
- **Verification depth** — lock-wait/throughput-aware concurrency modelling,
  multi-fix evaluation and production-like write mixes for trade-off analysis.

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
  that run `planguard gate`/`check` on migration PRs. (GitHub Checks + PR
  comment publishing is delivered in 0.2.0 `check` mode.)
- **Extensible rule packs** — user-defined diagnostic thresholds/rules and
  organisation-specific regression policies in `planguard.yml`.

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
