# Stage 4 (0.4.0) Assessment

Status: implementation baseline assessment. This document records what existed at
`0.3.0` (`8020ddd`), what Stage 4 changes, and which claims remain unverified.

## Scope and non-goals

Stage 4 builds on the local-first architecture established in Stages 1-3:

- PostgreSQL-first with an adapter boundary (`src/planguard/adapters/`);
- SQLite metadata store, no mandatory telemetry, cloud or hosted account;
- safety rules that forbid mutating non-isolated targets unless explicitly opted
  in, and never auto-execute migrations against external databases;
- stable CLI exit codes (0 ok, 1 generic, 2 config, 3 connection, 4 adapter,
  5 parse, 6 benchmark, 7 isolation, 8 storage, 10 gate/check/verify/drift);
- credential redaction in displayed URLs and persisted metadata.

Stage 4 does **not** publish to PyPI, push branches, sign off a production
release, or claim production readiness. Final acceptance testing is deferred
until explicitly approved.

## Baseline findings from 0.3.0

1. **ORM extraction** reconstructed representative SQL for SQLAlchemy,
   Django QuerySet and EF Core LINQ chains, with exact-output unit tests. Only
   static Python/C# source was validated; SQLAlchemy compile output had not
   been compared with reconstructed SQL, Django was not installed, and EF Core
   package/runtime availability had not been checked.
2. **PostgreSQL schema modeling** handled `CREATE TABLE`, `ALTER TABLE`
   (add/drop/type/rename column, add/drop constraint, rename table),
   `CREATE/DROP INDEX`, and table/column/constraint drift. Composite index
   ordering, partial indexes and dynamic SQL were present. Expression and
   covering indexes, generated columns, partitioned tables, views,
   materialized views, sequences, defaults, and constraint details were not
   modeled. Dependencies were either attributed to a table or dropped; there
   was no confirmed-vs-inferred distinction.
3. **Benchmarking** supported warm-up, repeated samples, IQR outlier trimming,
   p50/p95/p99, Welch t-test, Mann-Whitney U, Cohen's d, bootstrap CI helpers,
   session concurrency and dataset sizing. It lacked named reproducibility
   profiles, environment metadata capture, a cache policy, coefficient of
   variation/noise diagnostics, sample-sufficiency reporting, explicit
   plan-vs-timing regression flags and environment-comparability checks.
4. **Onboarding** included `scan`, `init`, `doctor`, `.env` expansion, URL
   discovery and config generation. Next-step guidance was Unix-centric and
   `doctor` had limited diagnostics for URL syntax, profiles and assets.
5. **Demo** content had no dedicated realistic e-commerce workload.
6. **Contributor surface** had a contributing guide, CI/release workflows and
   architecture/development docs, but lacked issue/PR templates, a code of
   conduct, ADRs and a contributor roadmap.
7. **Competitive analysis** did not exist as a standalone research document.

## Stage 4 implementation plan and evidence categories

| Area | Work | Evidence target |
|---|---|---|
| ORM validation | Runtime SQLAlchemy compile comparison; realistic static Django/EF Core fixtures; conservative refusal tests; extraction improvements for subqueries, `and_`/`or_`, `select_from`, scalar wrappers | Unit-tested + SQLAlchemy runtime-compiled; Django/EF Core static only unless runtime is present |
| Schema modeling | Extended catalog/parser/introspection for advanced PostgreSQL objects; migration history fixtures; confirmed vs inferred dependencies | Unit-tested + live PostgreSQL integration for introspection |
| Benchmark reproducibility | Profiles, environment capture, cache policy, CV/noise, sample sufficiency, bootstrap CI, plan/timing separation, comparability | Unit-tested + isolated local PostgreSQL integration |
| Onboarding | Platform-aware next steps, doctor diagnostics, URL validation, profile/config generation | Unit-tested |
| Demo | Deterministic e-commerce app, migrations (base/regression/fixed), seed, raw SQL and ORM queries, runbook | Unit-tested; isolated PostgreSQL scratch run where locally available |
| Contributor docs | CONTRIBUTING, CODE_OF_CONDUCT, issue/PR templates, ADRs, roadmap, ORM support | Documentation review |
| Competitive analysis | Evidence-based comparison with pgMustard, pganalyze, PoWA, RegreSQL, QueryDrift, HypoPG and related tools | Public documentation review; no unsupported "first/only" claims |

## Environment of record

The implementation environment available during Stage 4 was:

- Windows, Python 3.13.1, local PostgreSQL 16.11 on a throwaway port;
- SQLAlchemy 2.0.38 installed; `psycopg2` installed;
- Django not installed;
- .NET SDKs present, but EF Core runtime/NuGet package availability not assumed.

Results from other environments, database versions, cache states or hardware are
not implied by local validation. The final validation section of the handoff
records what was actually run.
