"""Schema dependency graph: links queries to the tables and columns they touch.

This powers migration impact analysis: when a schema change alters a table or
column, the graph identifies which benchmark queries must be re-measured.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

import sqlglot
from sqlglot import exp

from planguard.sql.parser import DEFAULT_DIALECT, parse_sql


@dataclass
class QueryDependencies:
    query_id: str
    tables: set[str] = field(default_factory=set)
    columns: set[str] = field(default_factory=set)  # "table.column" when table is known
    filters: set[str] = field(default_factory=set)  # "table.column"
    joins: set[str] = field(default_factory=set)
    order_by: set[str] = field(default_factory=set)
    group_by: set[str] = field(default_factory=set)


@dataclass
class SchemaChange:
    """A schema change parsed from migration SQL."""

    operation: str  # create_table | alter_table | drop_table | create_index | drop_index
    table: Optional[str] = None
    columns: set[str] = field(default_factory=set)
    index: Optional[str] = None
    raw: str = ""


class DependencyGraph:
    """Bidirectional map between queries and schema objects."""

    def __init__(self) -> None:
        self.queries: dict[str, QueryDependencies] = {}
        self.table_queries: dict[str, set[str]] = {}
        self.column_queries: dict[str, set[str]] = {}

    def add_query(self, query_id: str, sql: str, dialect: str = DEFAULT_DIALECT) -> QueryDependencies:
        deps = extract_dependencies(query_id, sql, dialect=dialect)
        self.queries[query_id] = deps
        for table in deps.tables:
            self.table_queries.setdefault(table, set()).add(query_id)
        for column in deps.columns:
            self.column_queries.setdefault(column, set()).add(query_id)
        return deps

    def add_queries(self, items: Iterable[tuple[str, str]], dialect: str = DEFAULT_DIALECT) -> None:
        for query_id, sql in items:
            self.add_query(query_id, sql, dialect=dialect)

    def affected_queries(self, changes: Iterable[SchemaChange]) -> set[str]:
        affected: set[str] = set()
        for change in changes:
            if change.table:
                table = _normalize_ident(change.table)
                affected |= self.table_queries.get(table, set())
                # A column-level change is more precise: if we know the columns
                # and the queries' column usage, narrow down.
                if change.columns:
                    narrowed: set[str] = set()
                    for col in change.columns:
                        narrowed |= self.column_queries.get(f"{table}.{_normalize_ident(col)}", set())
                    if narrowed:
                        affected |= narrowed
                    else:
                        affected |= self.table_queries.get(table, set())
        return affected

    def queries_for_table(self, table: str) -> set[str]:
        return set(self.table_queries.get(_normalize_ident(table), set()))

    def to_dict(self) -> dict:
        return {
            "queries": {
                qid: {
                    "tables": sorted(d.tables),
                    "columns": sorted(d.columns),
                    "filters": sorted(d.filters),
                    "joins": sorted(d.joins),
                    "order_by": sorted(d.order_by),
                    "group_by": sorted(d.group_by),
                }
                for qid, d in self.queries.items()
            },
            "table_queries": {k: sorted(v) for k, v in self.table_queries.items()},
            "column_queries": {k: sorted(v) for k, v in self.column_queries.items()},
        }


def _normalize_ident(name: str) -> str:
    return name.strip().strip('"').lower()


def _column_ref(
    column: exp.Column,
    aliases: dict[str, str],
    default_table: Optional[str] = None,
) -> tuple[Optional[str], str]:
    table = column.table or ""
    col = column.name
    table = _normalize_ident(table)
    col = _normalize_ident(col)
    if table in aliases:
        table = aliases[table]
    elif not table and default_table:
        # Unqualified column in a single-table query: attribute it to that table.
        table = default_table
    return (table or None, col)


def _table_aliases(tree: exp.Expression) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        real = _normalize_ident(table.name)
        alias = _normalize_ident(table.alias) if table.alias else real
        aliases[alias] = real
        aliases.setdefault(real, real)
    return aliases


def extract_dependencies(query_id: str, sql: str, dialect: str = DEFAULT_DIALECT) -> QueryDependencies:
    deps = QueryDependencies(query_id=query_id)
    tree = parse_sql(sql, dialect=dialect)
    if tree is None:
        return deps

    aliases = _table_aliases(tree)
    real_tables = {aliases[name] for name in aliases}
    default_table = next(iter(real_tables)) if len(real_tables) == 1 else None
    for table in tree.find_all(exp.Table):
        name = _normalize_ident(table.name)
        if name:
            deps.tables.add(name)

    def add_columns(expr: Optional[exp.Expression], target: set[str]) -> None:
        if expr is None:
            return
        for col in expr.find_all(exp.Column):
            table, name = _column_ref(col, aliases, default_table)
            target.add(f"{table}.{name}" if table else name)
            if table:
                deps.columns.add(f"{table}.{name}")

    add_columns(tree.args.get("where"), deps.filters)
    add_columns(tree.args.get("order"), deps.order_by)
    add_columns(tree.args.get("group"), deps.group_by)
    for join in tree.find_all(exp.Join):
        add_columns(join.args.get("on"), deps.joins)
        add_columns(join.args.get("using"), deps.joins)

    # All referenced columns (including projections) for dependency tracking.
    for col in tree.find_all(exp.Column):
        table, name = _column_ref(col, aliases, default_table)
        if table:
            deps.columns.add(f"{table}.{name}")
    return deps


# ---------------------------------------------------------------------------
# Migration parsing
# ---------------------------------------------------------------------------


def parse_schema_changes(sql_text: str, dialect: str = DEFAULT_DIALECT) -> list[SchemaChange]:
    """Extract schema changes (tables/columns/indexes) from migration SQL."""
    changes: list[SchemaChange] = []
    try:
        trees = sqlglot.parse(sql_text, read=dialect)
    except Exception:
        return changes

    for tree in trees:
        if tree is None:
            continue
        if isinstance(tree, exp.Create):
            kind = (tree.args.get("kind") or "").upper()
            if kind == "INDEX" or isinstance(tree.this, exp.Index):
                index_expr = tree.this if isinstance(tree.this, exp.Index) else tree.args.get("index")
                table_name = None
                index_name = None
                columns = set()
                if isinstance(index_expr, exp.Index):
                    index_name = _normalize_ident(index_expr.name) if index_expr.name else None
                    table_expr = index_expr.args.get("table")
                    if isinstance(table_expr, exp.Table) and table_expr.name:
                        table_name = _normalize_ident(table_expr.name)
                    columns = _index_columns(index_expr)
                changes.append(
                    SchemaChange(
                        "create_index",
                        table_name,
                        columns,
                        index=index_name,
                        raw=tree.sql(dialect=dialect),
                    )
                )
                continue

            table_expr = tree.this
            table_name = None
            columns = set()
            if isinstance(table_expr, exp.Schema):
                table_name = _normalize_ident(table_expr.this.name) if isinstance(table_expr.this, exp.Table) else None
                for col_def in table_expr.expressions:
                    if isinstance(col_def, exp.ColumnDef):
                        columns.add(_normalize_ident(col_def.name))
            elif isinstance(table_expr, exp.Table):
                table_name = _normalize_ident(table_expr.name)
            if kind == "TABLE":
                changes.append(SchemaChange("create_table", table_name, columns, raw=tree.sql(dialect=dialect)))
        elif isinstance(tree, exp.Alter):
            table_name = _normalize_ident(tree.this.name) if isinstance(tree.this, exp.Table) else None
            columns = set()
            for action in tree.args.get("actions", []):
                if isinstance(action, exp.ColumnDef):
                    columns.add(_normalize_ident(action.name))
                elif isinstance(action, exp.AlterColumn):
                    columns.add(_normalize_ident(action.name))
                elif isinstance(action, exp.Drop) and (action.args.get("kind") or "").upper() == "COLUMN":
                    for target in action.args.get("tables") or []:
                        if isinstance(target, (exp.Column, exp.Table)) and target.name:
                            columns.add(_normalize_ident(target.name))
            changes.append(SchemaChange("alter_table", table_name, columns, raw=tree.sql(dialect=dialect)))
        elif isinstance(tree, exp.Drop):
            kind = (tree.args.get("kind") or "").upper()
            targets = [t for t in (tree.args.get("tables") or []) if isinstance(t, exp.Table) and t.name]
            if isinstance(tree.this, exp.Table) and tree.this.name:
                targets.append(tree.this)
            for target in targets:
                name = _normalize_ident(target.name)
                if kind == "TABLE":
                    changes.append(SchemaChange("drop_table", name, raw=tree.sql(dialect=dialect)))
                elif "INDEX" in kind:
                    changes.append(SchemaChange("drop_index", None, index=name, raw=tree.sql(dialect=dialect)))
        elif isinstance(tree, exp.Index):
            # Fallback for DROP INDEX parsed as Index node
            changes.append(SchemaChange("drop_index", None, index=tree.name, raw=tree.sql(dialect=dialect)))
    return changes


def _index_columns(index_expr: exp.Index) -> set[str]:
    """Extract plain column names from a ``CREATE INDEX`` definition."""
    columns: set[str] = set()
    params = index_expr.args.get("params")
    raw_columns = params.args.get("columns") if isinstance(params, exp.IndexParameters) else None
    for ordered in raw_columns or []:
        expr = ordered.this if isinstance(ordered, exp.Ordered) else ordered
        column = expr.find(exp.Column) if isinstance(expr, exp.Expression) else None
        if column is not None and column.name:
            columns.add(_normalize_ident(column.name))
    return columns


def _index_name(tree: exp.Create) -> Optional[str]:
    index = tree.this if isinstance(tree.this, exp.Index) else tree.args.get("index")
    if isinstance(index, exp.Index):
        return index.name
    return None
