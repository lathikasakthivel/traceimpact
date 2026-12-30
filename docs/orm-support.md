# ORM and query-builder extraction

TraceImpact's `traceimpact code` command statically scans Python and C# source files
for SQL and reconstructs **representative** SQL for common ORM query-builder
chains. The goal is attribution and fingerprinting for drift/impact analysis
("this function reads these tables/columns"), not byte-for-byte reproduction of
what an ORM emits at runtime.

Extraction is deliberately conservative:

- Reconstructed SQL is parsed with sqlglot and fingerprinted with the same
  canonicalizer as hand-written SQL.
- If a construct cannot be represented safely, the builder is **skipped** instead
  of emitting guessed SQL. Raw SQL in the same file is still extracted.
- Literals are kept only when they are literal constants in source. Runtime
  parameters become placeholders (`:name`, `%s`, `@p0`) instead of invented
  values.
- Extraction never connects to a database or imports application code.

This is not full framework support. It covers the common read patterns below
and refuses the rest. See [Limitations](#limitations) and
[Validation evidence](#validation-evidence) for what was actually compared with
runtime compilers.

## Supported patterns

### SQLAlchemy (Python, 1.4/2.0 style)

Fixtures: `tests/fixtures/orm/sqlalchemy_service.py`,
`tests/fixtures/orm/alembic_migration.py`.

| Pattern | Example | Representative SQL |
|---|---|---|
| Column projection | `select(Order.id)` | `SELECT "id" FROM orders` |
| Full model | `select(Order)` | `SELECT * FROM orders` |
| Legacy `Query` | `session.query(Order)` | `SELECT * FROM orders` |
| Filters with comparisons | `select(Order.id).where(Order.status == "paid", Order.total > 100)` | `... WHERE "status" = 'paid' AND "total" > 100` |
| Boolean expressions | `where(or_(and_(...), ...))`, `.filter(or_(...))` | `AND` / `OR` / `NOT` groups |
| Bind parameters | `where(Order.customer_id == customer_id)` | `... "customer_id" = :customer_id` |
| `in_` with literal collection | `Order.id.in_([1, 2, 3])` | `... "id" IN (1, 2, 3)` |
| Ordering | `.order_by(Order.created_at.desc())` | `ORDER BY "created_at" DESC` |
| Grouping / aggregates | `select(Order.customer_id, func.sum(Order.total).label("revenue")).group_by(...).having(...)` | `GROUP BY` / `HAVING` / aggregate in projection and ordering |
| Scalar aggregate wrappers | `select(func.count()).select_from(Order)` | `SELECT count(*) FROM orders` |
| Explicit joins | `.join(Customer, Order.customer_id == Customer.id)` | `JOIN customers ON ...` |
| Limit / offset | `.limit(20).offset(10)`, `Query[10:20]` | `LIMIT` / `OFFSET` |
| `text()` / `sa.text()` | `session.execute(sa.text("SELECT ..."))` | raw SQL attributed once |

`select_from(Model)` is validated against the selected model. Eager-load options
such as `.options(selectinload(Order.items))` are ignored for the representative
statement (the primary query is still extracted; relationship loader queries are
not synthesized).

### Django ORM (Python)

Fixture: `tests/fixtures/orm/django_views.py`.

Supported QuerySet methods: `filter`, `exclude`, `order_by`, `values`,
`values_list`, `only`, `count`, `exists`, `first`, slicing (`[:20]`, `[10:20]`),
`raw(...)`.

- Lookup suffixes: `exact`, `gt`, `gte`, `lt`, `lte`, `in` (literal list),
  `isnull`, `contains`/`icontains`/`startswith`/`istartswith`/`endswith`/`iendswith`
  (rendered with `LIKE`/`ILIKE` only when semantics are clear), and negated
  lookups via `exclude`.
- Foreign-key column filters such as `filter(customer_id=...)` are supported.
- Default ordering, explicit ordering (`-created_at`), `.values(...)`
  projections and slicing are reconstructed.
- `select_related("customer")` does not synthesize a JOIN; the primary query is
  still extracted and the relationship access is not attributed as a join.

### EF Core / LINQ (C#)

Fixture: `tests/fixtures/orm/efcore/OrderService.cs`.

Supported fluent chains on `DbSet`: `Where`, `OrderBy`/`OrderByDescending`,
`ThenBy`, `Skip`, `Take`, `Select` (simple/anonymous projections), `CountAsync`,
`AnyAsync`, `FirstAsync`/`FirstOrDefaultAsync`, `SingleAsync`, `ToListAsync`,
`AsNoTracking`, simple `Include` (noted but joins are not synthesized),
`FromSqlRaw`, `FromSqlInterpolated`, `ExecuteSqlRaw`.

Simple `Where` predicates support `&&`, `||`, `!`, comparisons, equality with
literals or parameters, `StartsWith`/`EndsWith`/`Contains` on strings, and
anonymous projections of scalar properties. Interpolated raw SQL parameters
become `@p0`, `@p1`, ...

### Raw SQL and migrations

- Python `cursor.execute(...)`, `connection.execute(...)`,
  `session.execute(text(...))`, and Alembic `op.execute(...)` calls with literal
  strings are extracted as `raw_sql`.
- `op.execute(sa.text(...))` is deduplicated to one attribution.
- `f"..."` strings and `%`-formatted SQL are **not** fabricated.
- C# `FromSqlRaw("...")` and `FromSqlInterpolated($"...")` are extracted; the
  interpolated form uses `@p0` placeholders.

## Refused patterns (explicitly skipped)

These are covered by `tests/fixtures/orm/*unsupported*` and unit tests; the
extractor emits nothing for them rather than approximating.

### SQLAlchemy

- Subqueries, CTEs, `Exists`, `scalar_subquery`, `subquery`, `cte`, `alias`
- Filters on SQL functions (`func.lower(...) == ...`)
- Relationship joins (`join(Order.customer)`)
- `IN` lists supplied from opaque runtime variables
- Dynamic/opaque `limit()` / `offset()`
- Window functions and window annotations
- Unrecognized expression shapes in `where`/`having`

### Django

- `Q` objects and other expression predicates
- Relation traversal (`customer__country=...`)
- `annotate` / aggregate projections
- `F` expressions and expression filters
- `Subquery` / `OuterRef` / `Exists`
- `distinct("field")`
- Random ordering (`order_by("?")`)
- Unknown lookup suffixes or non-literal `in` lists

### EF Core

- String functions (`ToLower`, `ToUpper`, `Trim`, etc.)
- Navigation-property traversal in predicates (`o.Customer.Country == ...`)
- Opaque predicates/variables (`Where(predicate)`)
- Group-by/projection expressions
- Interpolated values inside `Where` predicates
- Complex anonymous-object projections beyond simple column selection

## Representative vs runtime SQL

Reconstructed SQL is intentionally canonical, not a copy of runtime SQL:

- Full-model queries emit `SELECT *`, while ORMs expand explicit column lists.
- FK filters may appear as `"customer_id"` even if the runtime compiler aliases
  columns; WHERE/ORDER/LIMIT semantics are the same.
- `CountAsync` / `exists` / `first` may compile to `SELECT count(*)` or `LIMIT 1`
  at runtime; the representative shape preserves the table and predicates.
- `Include`/`select_related`/`selectinload` can add JOINs or extra queries at
  runtime; TraceImpact does not synthesize loader statements. N+1 discovery relies
  on the source scan/project heuristics, not on static reconstruction of every
  lazy load.
- Values bound at runtime are placeholders in both forms; literal constants that
  appear in source are kept as literals.
- `LIMIT`/`OFFSET` ordering differs between ORMs but is normalized when
  validating semantics.

Therefore a representative statement should not be compared string-for-string
to `ToQueryString()` or `QuerySet.query.__str__()`. The tests compare semantic
clauses (tables, projections, joins, filters, grouping, ordering, pagination),
normalizing quoting, parameter spelling, literals and limit/offset order.

## Validation evidence

Evidence labels used in the Stage 4 handoff:

| Evidence | Status | What was checked |
|---|---|---|
| Static extraction fixtures + refusal tests | Unit-tested | 8 SQLAlchemy, 7 Django, 7 EF Core queries; all refused fixtures return `[]`; attribution/line/fingerprint checks |
| SQLAlchemy runtime compile comparison | Real-environment-validated (local) | SQLAlchemy 2.0.38 in the implementation environment; `select(...)` statements compiled with the PostgreSQL dialect and compared clause-by-clause against extracted SQL (`test_sqlalchemy_static_sql_matches_runtime_compiled_queries`) |
| Django runtime compile comparison | Real-environment-validated (local, optional) | Django 6.0.11 installed into a temporary directory outside the repository (`%TEMP%\opencode\traceimpact-django`); `QuerySet.query.sql_with_params()` compared against extracted SQL when `PYTHONPATH` includes that directory. The normal test suite skips this test when Django is absent. |
| EF Core runtime `ToQueryString()` | Real-environment-validated (local probe, not a CI dependency) | .NET EF Core 10.0.8 + Npgsql.EntityFrameworkCore.PostgreSQL 10.0.2 probe under `%TEMP%\opencode\efprobe` printed SQL for `RecentPaid`, `PageTotals`, `PaidCount` (Where shape), `HasLargeOrder`, `Search`. Tables, predicates, ordering, pagination, `StartsWith` → `LIKE 'A%'`, and `Include` → `INNER JOIN` matched the semantic expectations described above. |
| Other ORMs/frameworks | Not yet verified | SQLModel, Tortoise, Peewee, Dapper, Prisma, TypeORM, Hibernate/JPA, ActiveRecord, etc. are not covered. |
| All databases/dialects | Not yet verified | The extractor targets PostgreSQL-oriented SQL; other dialects rely on sqlglot and are not runtime-validated. |

Observed EF Core probe output (for reference, quoting/formatting preserved):

```text
RecentPaid: SELECT o."Id", o."CreatedAt", o."CustomerId", o."Name", o."Status", o."Total"
FROM "Orders" AS o
WHERE o."CustomerId" = @customerId AND o."Status" = 'paid'
ORDER BY o."CreatedAt" DESC
LIMIT @p

PageTotals: SELECT o."Id", o."Total"
FROM "Orders" AS o
WHERE o."Total" > 100
ORDER BY o."Id"
LIMIT @p1 OFFSET @p

PaidCount (Where shape): SELECT o."Id", ...
FROM "Orders" AS o
WHERE o."Status" = 'paid'

HasLargeOrder: SELECT o."Id", ...
FROM "Orders" AS o
WHERE o."Total" >= 500 AND o."Status" <> 'cancelled'

Search: SELECT o."Id", ..., c."Id", c."Country"
FROM "Orders" AS o
INNER JOIN "Customers" AS c ON o."CustomerId" = c."Id"
WHERE o."Name" LIKE 'A%' AND o."Status" = 'open'
```

The static extractor's `Search` fixture intentionally omits the `Include` JOIN
from its representative SQL; the probe confirms runtime emits a JOIN, which is
why the fixture tests assert primary-table semantics rather than exact SQL.

### Reproducing the checks

```bash
# Static + SQLAlchemy runtime comparison
python -m pytest -o addopts="" -q tests/unit/test_orm_validation.py tests/unit/test_orm_extraction.py

# Optional Django runtime comparison (Django is not a project dependency)
# Install Django into a scratch target outside the repo, then add it to PYTHONPATH.
python -m pip install --target "%TEMP%/traceimpact-django" django
PYTHONPATH="%TEMP%/traceimpact-django" python -m pytest -o addopts="" -q tests/unit/test_orm_validation.py
```

No Django or .NET package was added to TraceImpact's dependencies or CI by this
validation; those runtime probes are optional evidence, not persistent test
requirements.

### Runtime instrumentation evidence (Stage 5 / 0.5.0)

Static extraction still cannot see loop counts or runtime endpoint context.
Stage 5 adds opt-in **runtime** instrumentation for Python applications, which
is separate from the static extractor:

- `instrument_sqlalchemy(recorder, engine)` attaches SQLAlchemy cursor events
  and returns an unsubscribe callable; executed SQL is normalised and recorded
  per request without parameter values.
- `instrument_connection(recorder, connection)` proxies a PEP 249
  connection/cursor (`execute`, `executemany`, `callproc`).
- `django_execute_wrapper(recorder)` / `django_instrumentation(recorder, conn)`
  integrate with Django's `connection.execute_wrapper(...)`.

Local validation evidence: `tests/integration/test_stage5_postgres.py` runs
real SQLAlchemy 2.0.38 queries against PostgreSQL 16.11 (an N+1 loop of 7
queries/request before vs 2 queries/request batched after, N+1 finding removed,
comparison verdict `improved`), a live psycopg2 DB-API proxy run (execute,
executemany, error request; literal/secret redaction; N+1 detection) and an
optional live Django 6.0.11 `execute_wrapper` run when Django is available on
`PYTHONPATH`. Unit tests cover fake DB-API/SQLAlchemy/Django hooks and
WSGI/ASGI middleware. N+1 detection is a heuristic on observed query shapes
and binding-token variation; see [architecture.md](architecture.md#stage-5-additions-050).
Runtime integration does not change the static reconstruction rules or
coverage below.

## Limitations

- Only Python and C# source files are scanned.
- stale/dynamic queries built across helpers, dependency injection or dynamic
  attribute access are not reconstructed.
- SQLAlchemy: ORM relationships, subqueries/CTEs, window functions, function
  expressions and opaque parameters are refused rather than approximated.
- Django: Q/F expressions, annotations, relation traversals, subqueries,
  distinct-on and random ordering are refused.
- EF Core: string functions, navigation traversal and complex projections are
  refused; only fluent `DbSet` chains in scanned files are recognized.
- `Include`/`select_related`/`selectinload` loader queries are not synthesized
  statically, so their extra JOINs or N+1 follow-ups are not attributed to
  distinct query fingerprints by the static extractor. Use the opt-in Python
  runtime instrumentation (`traceimpact.runtime`) to observe actual executed
  statements, N+1 loops and endpoint attribution.
- Runtime integrations cover Python only (SQLAlchemy, PEP 249/psycopg2-style
  connections, Django `execute_wrapper`, WSGI/ASGI). Native EF Core/Npgsql
  runtime hooks are deferred; C# remains static-only.
- The representative SQL is for attribution/fingerprinting and should not be
  pasted into benchmarks as a replacement for the real ORM query.
- Framework support claims must stay scoped to the fixtures and runtime versions
  above; this is not a claim of full SQLAlchemy/Django/EF Core coverage.
