# 0005 — Versioned schema catalog with confirmed vs. inferred dependencies and uncertainty notes

Status: Accepted (Stage 3; extended in Stage 4)

## Context

PlanGuard analyzes migrations statically without executing them against the
target. Real PostgreSQL migrations include composite/partial/expression
indexes, foreign keys, constraints, generated columns, partitioned tables,
views/materialized views, sequences and procedural SQL that may be dynamic or
conditional. Pretending every object is known would create false confidence and
false drift.

## Decision

- Build a versioned, content-addressed schema catalog from ordered migrations
  using statement parsing; catalog object fields are additive and normalized
  for comparison.
- Model tables, columns (including defaults/generated expressions), indexes
  (method, columns, expressions, predicate, includes, unique), constraints (FK
  actions, check expressions, unique/exclusion details), views/materialized
  views, sequences and partition bounds where parseable.
- Rewrite identifiers on column/table renames across indexes, predicates,
  constraints and generated expressions (skipping string literals) so renames
  do not create false drift.
- Record uncertainty explicitly: unparseable/unsupported procedural SQL and
  dynamic/conditional guards become `SchemaCatalog.notes` and dynamic/
  conditional annotations, surfaced in impact and drift reports.
- Dependency attribution distinguishes `columns` (confirmed in query context)
  from `inferred_columns` (unqualified columns in multi-table queries) and
  records parse status/notes; inferred columns never inflate confirmed columns.
- Live introspection reads PostgreSQL catalogs; drift compares a modelled
  subset, normalizes predicates/expressions/partition bounds and ignores
  unmodelled named live constraints. `--replay` introspects an isolated
  migration replay without mutating the target.
- Never auto-execute migrations against external databases.

## Consequences

- Drift and impact are conservative and transparent about gaps.
- Procedural/dynamic SQL is annotated rather than expanded; complex DDL may be
  recorded as raw changes with incomplete details.
- Catalog and drift output remain additive for compatibility; schema version
  hashes change when modelled catalog content changes.
