"""Static SQL anti-pattern detection.

These checks complement plan diagnostics: they look at the *query text* for
patterns that commonly indicate performance problems even before execution.
"""

from __future__ import annotations

from typing import Optional

from sqlglot import exp

from traceimpact.models.query import SqlPattern
from traceimpact.sql.parser import DEFAULT_DIALECT, parse_sql


def analyze_sql_patterns(sql: str, dialect: str = DEFAULT_DIALECT) -> list[SqlPattern]:
    """Return structural anti-patterns found in a SQL statement."""
    tree = parse_sql(sql, dialect=dialect)
    if tree is None:
        return []

    patterns: list[SqlPattern] = []

    def add(
        code: str,
        title: str,
        message: str,
        *,
        severity: str = "warning",
        evidence: Optional[dict] = None,
        recommendation: Optional[str] = None,
    ) -> None:
        patterns.append(
            SqlPattern(
                code=code,
                severity=severity,
                title=title,
                message=message,
                evidence=evidence or {},
                recommendation=recommendation,
            )
        )

    # 1. SELECT *
    if _has_select_star(tree):
        add(
            "select_star",
            "SELECT * returns all columns",
            "Selecting every column prevents index-only scans, increases network transfer and can "
            "break when the schema changes. Project only the columns you need.",
            severity="info",
            recommendation="List the required columns explicitly.",
        )

    # 2. Leading wildcard LIKE / ILIKE
    for like in list(tree.find_all(exp.Like)) + list(tree.find_all(exp.ILike)):
        pattern = like.expression
        if isinstance(pattern, exp.Literal) and pattern.is_string:
            value = str(pattern.this)
            if value.startswith("%") or value.startswith("_"):
                add(
                    "leading_wildcard_like",
                    "Leading-wildcard LIKE prevents B-tree index usage",
                    f"Pattern '{value}' starts with a wildcard, so a standard B-tree index cannot be "
                    "used and PostgreSQL falls back to a sequential scan.",
                    evidence={"pattern": value},
                    recommendation="Use a trigram GIN index (pg_trgm), full-text search, or a prefix match.",
                )
                break

    # 3. Function applied to a column in WHERE (prevents plain index usage)
    where = tree.args.get("where")
    if where is not None:
        for func in where.find_all(exp.Func):
            if _function_wraps_column(func):
                add(
                    "function_on_column",
                    "Function applied to a column in a filter",
                    f"Predicate uses {func.sql(dialect=dialect)}, which prevents PostgreSQL from using a "
                    "plain B-tree index on the column unless a matching expression index exists.",
                    evidence={"expression": func.sql(dialect=dialect)},
                    recommendation="Rewrite the predicate or create an expression index matching the function.",
                )
                break

    # 4. NOT IN (NULL-handling and anti-join inefficiency)
    for not_node in tree.find_all(exp.Not):
        if isinstance(not_node.this, exp.In):
            add(
                "not_in",
                "NOT IN subquery can be slow and NULL-sensitive",
                "NOT IN with a subquery often produces an anti-join that the planner handles poorly and "
                "has surprising semantics when NULLs are present.",
                severity="info",
                recommendation="Prefer NOT EXISTS or a LEFT JOIN ... IS NULL pattern.",
            )
            break

    # 5. OR conditions in WHERE
    if where is not None:
        ors = list(where.find_all(exp.Or))
        if ors:
            add(
                "or_in_where",
                "OR predicates in WHERE can prevent efficient index use",
                "OR conditions across different columns may force a sequential scan or a bitmap OR; "
                "verify the plan and consider a composite index or UNION ALL.",
                severity="info",
                evidence={"count": len(ors)},
            )

    # 6. ORDER BY without LIMIT
    order = tree.args.get("order")
    limit = tree.args.get("limit")
    if order is not None and limit is None and isinstance(tree, exp.Select):
        add(
            "missing_limit",
            "ORDER BY without LIMIT",
            "Sorting the full result set requires work proportional to the table size. Add a LIMIT if "
            "only the first rows are needed.",
            severity="info",
            recommendation="Add LIMIT when paginating, or ensure an index matches the ORDER BY.",
        )

    # 7. Large OFFSET pagination
    offset = tree.args.get("offset")
    if offset is not None:
        offset_val = _int_value(offset.expression)
        if offset_val is not None and offset_val >= 1000:
            add(
                "large_offset",
                "Large OFFSET pagination",
                f"OFFSET {offset_val} makes PostgreSQL scan and discard {offset_val} rows before "
                "returning results.",
                evidence={"offset": offset_val},
                recommendation="Use keyset pagination (WHERE key > last_key ORDER BY key LIMIT n).",
            )

    # 8. ORDER BY random()
    if order is not None:
        for expr in order.expressions:
            text = expr.sql(dialect=dialect).lower()
            if "random()" in text:
                add(
                    "order_by_random",
                    "ORDER BY random() forces a full sort",
                    "Ordering by random() computes a random value for every row and sorts the whole set.",
                    recommendation="Select random rows with TABLESAMPLE or fetch candidate ids first.",
                )
                break

    # 9. Very large IN lists
    for in_node in tree.find_all(exp.In):
        if in_node.expressions and len(in_node.expressions) > 100:
            add(
                "large_in_list",
                "Very large IN list",
                f"IN list contains {len(in_node.expressions)} values, which increases planning time and "
                "can produce a poor plan.",
                evidence={"size": len(in_node.expressions)},
                recommendation="Use a VALUES join, a temporary table, or ANY(array).",
            )
            break

    # 10. Implicit cross joins / joins without a condition
    for join in tree.find_all(exp.Join):
        kind = (join.args.get("kind") or "").upper()
        has_condition = join.args.get("on") is not None or join.args.get("using") is not None
        if not has_condition and kind != "CROSS":
            add(
                "join_without_condition",
                "JOIN without an ON/USING condition",
                "A join without a predicate behaves like a cross join and multiplies row counts.",
                severity="warning",
                evidence={"join": join.sql(dialect=dialect)},
            )

    # 11. Subquery inside WHERE
    if where is not None:
        subqueries = list(where.find_all(exp.Subquery))
        if subqueries:
            add(
                "subquery_in_where",
                "Subquery used inside WHERE",
                "Subqueries in predicates may be executed repeatedly (especially correlated subqueries). "
                "Compare with a JOIN or a lateral/CTE alternative.",
                severity="info",
                evidence={"count": len(subqueries)},
            )

    # 12. Repeated identical subqueries
    subquery_texts: dict[str, int] = {}
    for sub in tree.find_all(exp.Subquery):
        text = sub.sql(dialect=dialect)
        subquery_texts[text] = subquery_texts.get(text, 0) + 1
    repeated = {k: v for k, v in subquery_texts.items() if v > 1}
    if repeated:
        add(
            "repeated_subquery",
            "Repeated identical subquery",
            "The same subquery appears multiple times; a CTE or temporary result may avoid repeated work.",
            evidence={"occurrences": len(repeated)},
        )

    # 13. DISTINCT with large projection
    if isinstance(tree, exp.Select) and tree.args.get("distinct") is not None:
        add(
            "select_distinct",
            "SELECT DISTINCT may mask duplicate-producing joins",
            "DISTINCT forces a sort or hash aggregation over the full result. Check whether the "
            "duplicates come from an unexpected join fan-out.",
            severity="info",
        )

    return patterns


def _has_select_star(tree: exp.Expression) -> bool:
    for select in tree.find_all(exp.Select):
        for projection in select.expressions:
            if isinstance(projection, exp.Star):
                return True
            if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
                return True
    return False


def _function_wraps_column(func: exp.Func) -> bool:
    harmless = {"Now", "CurrentTimestamp", "CurrentDate", "CurrentTime", "Random"}
    if type(func).__name__ in harmless:
        return False
    # Only consider functions directly containing a column reference.
    for child in func.iter_expressions():
        if isinstance(child, exp.Column):
            return True
    return False


def _int_value(node: Optional[exp.Expression]) -> Optional[int]:
    if node is None:
        return None
    if isinstance(node, exp.Literal) and not node.is_string:
        try:
            return int(float(node.this))
        except (TypeError, ValueError):
            return None
    return None
