# 0003 — Reconstruct representative ORM SQL conservatively and refuse ambiguity

Status: Accepted (Stage 3; expanded and runtime-validated in Stage 4)

## Context

Benchmark queries are often defined in `.sql` files, while application code
uses ORMs. Attributing a benchmark query to its source (and mapping code
changes to affected queries) requires comparing reconstructed SQL with
configured SQL. Exact reimplementation of every ORM compiler is infeasible and
would silently drift across framework versions.

## Decision

- Statically parse Python and C# source without importing/executing
  application code or connecting to a database.
- Reconstruct **representative** PostgreSQL SQL for common read patterns:
  SQLAlchemy `select()`/`query()` (projections, filters, boolean expressions,
  `in_`, ordering, grouping/having, aggregates, joins, limit/offset, `text()`),
  Django QuerySet filters/exclude/ordering/projections/slicing/`raw()`, and EF
  Core raw/interpolated SQL plus common LINQ chains.
- Refuse untranslatable constructs (subqueries/CTEs, relationship joins, `Q`
  objects, annotations, unknown lookups, relation traversal, opaque predicates,
  string functions, dynamic limits, etc.) instead of emitting guessed SQL.
  Refusal is silent for the builder (no SQL attribution) while raw SQL in the
  same file is still extracted.
- Deduplicate repeated extraction and record file/line/function/class/ORM/qid
  metadata for attribution.
- Validate extracted SQL against real runtime compilers where available
  (SQLAlchemy 2.0, Django 6.0 in a temporary environment, EF Core 10 probe);
  compare semantic clauses rather than byte-for-byte SQL.

## Consequences

- No false-positive fingerprint matches from guessed SQL; coverage is
  deliberately incomplete and documented in `docs/orm-support.md`.
- Full-model queries are representative (`SELECT *`), so fingerprints may not
  match runtime column-expanded SQL. qid tags are the reliable attribution
  path.
- Loader queries from eager loading (`select_related`, `Include`,
  `selectinload`) are not synthesized.
- PlanGuard does not automatically quantify N+1 loops in 0.4.0 (superseded
  for Python applications by opt-in runtime capture in 0.5.0; see
  [0006](0006-runtime-capture-and-analysis.md)).
