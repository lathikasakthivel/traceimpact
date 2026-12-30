"""Schema dependency graph: links queries to the tables and columns they touch.

This powers migration impact analysis: when a schema change alters a table or
column, the graph identifies which benchmark queries must be re-measured.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

import sqlglot
from sqlglot import exp

from traceimpact.sql.parser import DEFAULT_DIALECT, parse_sql, quiet_sqlglot, split_sql_statements

_ADD_CONSTRAINT_TYPES = tuple(t for t in (getattr(exp, "AddConstraint", None),) if isinstance(t, type))
_RENAME_COLUMN_TYPES = tuple(t for t in (getattr(exp, "RenameColumn", None),) if isinstance(t, type))
_ALTER_RENAME_TYPES = tuple(t for t in (getattr(exp, "AlterRename", None),) if isinstance(t, type))


@dataclass
class QueryDependencies:
    query_id: str
    tables: set[str] = field(default_factory=set)
    columns: set[str] = field(default_factory=set)  # "table.column" when table is known
    filters: set[str] = field(default_factory=set)  # "table.column"
    joins: set[str] = field(default_factory=set)
    order_by: set[str] = field(default_factory=set)
    group_by: set[str] = field(default_factory=set)
    # Columns referenced without a resolvable table qualifier (e.g. an
    # unqualified column in a multi-table query). Kept separate from
    # ``columns`` so callers can distinguish confirmed attribution from
    # inference instead of silently treating them as confirmed dependencies.
    inferred_columns: set[str] = field(default_factory=set)
    parse_status: str = "parsed"  # parsed | unparsed
    notes: list[str] = field(default_factory=list)


@dataclass
class SchemaChange:
    """A schema change parsed from migration SQL."""

    # create_table | alter_table | drop_table | create_index | drop_index |
    # add_constraint | drop_constraint | rename_column | rename_table
    operation: str
    table: Optional[str] = None
    columns: set[str] = field(default_factory=set)
    index: Optional[str] = None
    raw: str = ""
    constraints: set[str] = field(default_factory=set)
    details: dict[str, Any] = field(default_factory=dict)


class DependencyGraph:
    """Bidirectional map between queries and schema objects."""

    def __init__(self) -> None:
        self.queries: dict[str, QueryDependencies] = {}
        self.table_queries: dict[str, set[str]] = {}
        self.column_queries: dict[str, set[str]] = {}
        self.inferred_column_queries: dict[str, set[str]] = {}

    def add_query(self, query_id: str, sql: str, dialect: str = DEFAULT_DIALECT) -> QueryDependencies:
        deps = extract_dependencies(query_id, sql, dialect=dialect)
        self.queries[query_id] = deps
        for table in deps.tables:
            self.table_queries.setdefault(table, set()).add(query_id)
        for column in deps.columns:
            self.column_queries.setdefault(column, set()).add(query_id)
        # Inferred (unqualified) columns are indexed separately so impact
        # analysis can fall back to them without claiming confirmed attribution.
        for column in deps.inferred_columns:
            self.inferred_column_queries.setdefault(column, set()).add(query_id)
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
                        column_key = _normalize_ident(col)
                        narrowed |= self.column_queries.get(f"{table}.{column_key}", set())
                        # Unqualified references are inferred, not confirmed:
                        # include them only as a conservative fallback for
                        # queries that touch this table.
                        inferred = self.inferred_column_queries.get(column_key, set())
                        narrowed |= inferred & self.table_queries.get(table, set())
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
                    "inferred_columns": sorted(d.inferred_columns),
                    "parse_status": d.parse_status,
                    "notes": list(d.notes),
                }
                for qid, d in self.queries.items()
            },
            "table_queries": {k: sorted(v) for k, v in self.table_queries.items()},
            "column_queries": {k: sorted(v) for k, v in self.column_queries.items()},
            "inferred_column_queries": {k: sorted(v) for k, v in self.inferred_column_queries.items()},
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
        deps.parse_status = "unparsed"
        deps.notes.append("SQL could not be parsed; table/column dependencies are unknown.")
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
            else:
                # Unqualified column in a multi-table query: record as
                # inferred instead of silently dropping or over-claiming.
                deps.inferred_columns.add(name)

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
        else:
            deps.inferred_columns.add(name)
    if deps.inferred_columns:
        deps.notes.append(
            "Some columns were referenced without a table qualifier; attribution is inferred."
        )
    return deps


# ---------------------------------------------------------------------------
# Migration parsing
# ---------------------------------------------------------------------------


def _parse_trees(sql_text: str, dialect: str) -> list[exp.Expression]:
    """Parse SQL into ASTs, falling back to per-statement parsing.

    A single unsupported statement should not hide the rest of a migration
    file, so if batch parsing fails we split the script ourselves and parse
    each statement independently.
    """
    try:
        with quiet_sqlglot():
            return [tree for tree in sqlglot.parse(sql_text, read=dialect) if tree is not None]
    except Exception:
        pass
    trees: list[exp.Expression] = []
    try:
        statements = split_sql_statements(sql_text)
    except Exception:
        return trees
    for statement in statements:
        try:
            with quiet_sqlglot():
                tree = sqlglot.parse_one(statement.sql, read=dialect)
        except Exception:
            continue
        if tree is not None:
            trees.append(tree)
    return trees


def _constraint_label(constraint: exp.Expression) -> Optional[str]:
    """Human-readable name/kind for a table or column constraint expression."""
    if isinstance(constraint, exp.Constraint):
        name = constraint.this.name if isinstance(constraint.this, exp.Identifier) else str(constraint.this or "")
        if name:
            return _normalize_ident(name)
        inner = constraint.expressions[0] if constraint.expressions else None
        return _constraint_kind(inner) if inner is not None else "constraint"
    if isinstance(constraint, exp.ColumnConstraint):
        # sqlglot wraps inline column constraints (``NOT NULL``, ``PRIMARY
        # KEY``) in ColumnConstraint(kind=...); unwrap before classifying.
        inner = constraint.args.get("kind") or constraint.this
        return _constraint_kind(inner) if isinstance(inner, exp.Expression) else None
    return _constraint_kind(constraint)


def _constraint_kind(expr: Optional[exp.Expression]) -> Optional[str]:
    if expr is None:
        return None
    if isinstance(expr, (exp.PrimaryKey, exp.PrimaryKeyColumnConstraint)):
        return "primary_key"
    if isinstance(expr, exp.UniqueColumnConstraint):
        return "unique"
    if isinstance(expr, (exp.ForeignKey, exp.Reference)):
        return "foreign_key"
    if isinstance(expr, (exp.CheckColumnConstraint, getattr(exp, "Check", exp.CheckColumnConstraint))):
        return "check"
    if isinstance(expr, exp.NotNullColumnConstraint):
        return "not_null"
    if type(expr).__name__ == "ExcludeColumnConstraint":
        return "exclusion"
    # DEFAULT / GENERATED / COLLATE and similar inline clauses are not
    # structural constraints we compare across catalogs.
    return None


def _names_from_expressions(expressions: Iterable[Any]) -> list[str]:
    names: list[str] = []
    for item in expressions or []:
        if item is None:
            continue
        if isinstance(item, exp.Identifier):
            raw = item.name
        elif isinstance(item, exp.Column):
            raw = item.name
        elif isinstance(item, exp.Ordered):
            inner = item.this
            raw = inner.name if isinstance(inner, (exp.Identifier, exp.Column)) else ""
        else:
            raw = getattr(item, "name", "") or ""
        name = _normalize_ident(str(raw)) if raw else ""
        if name and name not in names:
            names.append(name)
    return names


def _constraint_detail(node: exp.Expression, dialect: str, *, column_name: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Structured information for one table or column constraint."""
    name: Optional[str] = None
    inner = node
    if isinstance(node, exp.ColumnConstraint):
        if isinstance(node.this, exp.Identifier) and node.this.name:
            name = _normalize_ident(node.this.name)
        inner = node.args.get("kind") or node.this
    elif isinstance(node, exp.Constraint):
        if isinstance(node.this, exp.Identifier) and node.this.name:
            name = _normalize_ident(node.this.name)
        inner = node.expressions[0] if node.expressions else None
    if not isinstance(inner, exp.Expression):
        return None
    kind = _constraint_kind(inner)
    if kind is None:
        inner_type = type(inner).__name__
        if "Exclude" in inner_type:
            kind = "exclusion"
        else:
            return None
    cols: list[str] = []
    ref_table: Optional[str] = None
    ref_columns: list[str] = []
    on_delete: Optional[str] = None
    on_update: Optional[str] = None
    reference: Optional[exp.Expression] = None

    if isinstance(inner, exp.ForeignKey):
        cols = _names_from_expressions(inner.expressions)
        ref = inner.args.get("reference")
        reference = ref if isinstance(ref, exp.Expression) else None
    elif isinstance(inner, exp.Reference):
        reference = inner
        if column_name:
            cols = [column_name]
    elif isinstance(inner, exp.PrimaryKey):
        cols = _names_from_expressions(inner.expressions)
    elif isinstance(inner, exp.UniqueColumnConstraint):
        target = inner.this
        if isinstance(target, exp.Schema):
            cols = _names_from_expressions(target.expressions)
        elif isinstance(target, (exp.Identifier, exp.Column)):
            cols = _names_from_expressions([target])
    elif column_name:
        cols = [column_name]

    definition_cols = cols or [
        _normalize_ident(col.name) for col in inner.find_all(exp.Column) if col.name
    ]
    if reference is not None:
        ref_target = reference.this
        if isinstance(ref_target, exp.Schema):
            if isinstance(ref_target.this, exp.Table) and ref_target.this.name:
                ref_table = _normalize_ident(ref_target.this.name)
            ref_columns = _names_from_expressions(ref_target.expressions)
        elif isinstance(ref_target, exp.Table) and ref_target.this.name:
            ref_table = _normalize_ident(ref_target.this.name)
        option_texts = [
            opt.sql(dialect=dialect) if isinstance(opt, exp.Expression) else str(opt)
            for opt in (reference.args.get("options") or [])
        ]
        for text in option_texts:
            upper = text.upper().strip()
            if upper.startswith("ON DELETE"):
                on_delete = upper[len("ON DELETE") :].strip()
            elif upper.startswith("ON UPDATE"):
                on_update = upper[len("ON UPDATE") :].strip()
    detail: dict[str, Any] = {
        "kind": kind,
        "columns": definition_cols,
        "definition": inner.sql(dialect=dialect),
    }
    if name:
        detail["name"] = name
    if ref_table:
        detail["references_table"] = ref_table
    if ref_columns:
        detail["references_columns"] = ref_columns
    if on_delete:
        detail["on_delete"] = on_delete
    if on_update:
        detail["on_update"] = on_update
    return detail


def _column_def_details(col_def: exp.ColumnDef, dialect: str) -> tuple[dict[str, Any], set[str], list[dict[str, Any]]]:
    col_name = _normalize_ident(col_def.name)
    dtype = col_def.args.get("kind")
    detail: dict[str, Any] = {
        "type": dtype.sql(dialect=dialect) if isinstance(dtype, exp.Expression) else str(dtype or ""),
        "not_null": False,
        "default": None,
        "generated": None,
        "identity": None,
    }
    labels: set[str] = set()
    constraint_details: list[dict[str, Any]] = []
    for constraint in col_def.constraints:
        inner = constraint.args.get("kind") if isinstance(constraint, exp.ColumnConstraint) else constraint
        if isinstance(inner, exp.ComputedColumnConstraint):
            detail["generated"] = inner.this.sql(dialect=dialect) if isinstance(inner.this, exp.Expression) else str(inner.this)
        elif isinstance(inner, exp.DefaultColumnConstraint):
            detail["default"] = inner.this.sql(dialect=dialect) if isinstance(inner.this, exp.Expression) else str(inner.this)
        elif isinstance(inner, exp.GeneratedAsIdentityColumnConstraint):
            detail["identity"] = "always" if inner.args.get("this") else "by_default"
        if isinstance(inner, exp.NotNullColumnConstraint):
            detail["not_null"] = True
        label = _constraint_label(constraint)
        if label:
            labels.add(label)
        cdetail = _constraint_detail(constraint, dialect, column_name=col_name)
        if cdetail is not None:
            constraint_details.append(cdetail)
            if cdetail.get("kind") == "not_null":
                detail["not_null"] = True
    return {"name": col_name, **detail}, labels, constraint_details


def _property_expressions(tree: exp.Expression) -> list[exp.Expression]:
    props = tree.args.get("properties")
    if props is None:
        return []
    return list(getattr(props, "expressions", None) or [])


def _parse_command_fallback(tree: exp.Expression, dialect: str) -> list[SchemaChange]:
    """Recover a few common PostgreSQL DDL forms sqlglot leaves as Command."""
    raw = tree.sql(dialect=dialect)
    text = raw.strip()
    alter_match = re.match(
        r'ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:[A-Za-z_][\w$]*\.)?("?[A-Za-z_][\w$]*"?)',
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if not alter_match:
        return []
    table = _normalize_ident(alter_match.group(1))
    rename = re.search(
        r"RENAME\s+CONSTRAINT\s+(\"?[A-Za-z_][\w$]*\"?)\s+TO\s+(\"?[A-Za-z_][\w$]*\"?)",
        text,
        re.IGNORECASE,
    )
    if rename:
        return [
            SchemaChange(
                "rename_constraint",
                table,
                constraints={_normalize_ident(rename.group(1))},
                raw=text,
                details={"from": _normalize_ident(rename.group(1)), "to": _normalize_ident(rename.group(2))},
            )
        ]
    check = re.search(
        r"ADD\s+(?:CONSTRAINT\s+(\"?[A-Za-z_][\w$]*\"?)\s+)?CHECK\s*(\(.+\))",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if check:
        name = _normalize_ident(check.group(1)) if check.group(1) else None
        label = name or "check"
        return [
            SchemaChange(
                "add_constraint",
                table,
                raw=text,
                constraints={label},
                details={
                    "added_constraints": [label],
                    "constraint_details": [
                        {"kind": "check", "name": name, "columns": [], "definition": text}
                    ],
                },
            )
        ]
    return []


def parse_schema_changes(sql_text: str, dialect: str = DEFAULT_DIALECT) -> list[SchemaChange]:
    """Extract schema changes (tables/columns/indexes/constraints/objects) from migration SQL."""
    changes: list[SchemaChange] = []
    trees = _parse_trees(sql_text, dialect)

    for tree in trees:
        if tree is None:
            continue
        if isinstance(tree, exp.Command):
            changes.extend(_parse_command_fallback(tree, dialect))
            continue
        if isinstance(tree, exp.Create):
            kind = (tree.args.get("kind") or "").upper()
            if kind == "INDEX" or isinstance(tree.this, exp.Index):
                index_expr = tree.this if isinstance(tree.this, exp.Index) else tree.args.get("index")
                table_name = None
                index_name = None
                columns = set()
                raw_sql = tree.sql(dialect=dialect)
                details: dict[str, Any] = {
                    "unique": bool(tree.args.get("unique")),
                    "if_not_exists": bool(tree.args.get("exists")),
                    "concurrently": bool(tree.args.get("concurrently")),
                }
                if isinstance(index_expr, exp.Index):
                    index_name = _normalize_ident(index_expr.name) if index_expr.name else None
                    table_expr = index_expr.args.get("table")
                    if isinstance(table_expr, exp.Table) and table_expr.name:
                        table_name = _normalize_ident(table_expr.name)
                    columns = _index_columns(index_expr)
                    details["index_columns_ordered"] = _index_columns_ordered(index_expr)
                    details["unique"] = bool(
                        details["unique"]
                        or index_expr.args.get("unique")
                        or re.match(r"\s*CREATE\s+UNIQUE\s+INDEX", raw_sql, re.IGNORECASE)
                    )
                    params = index_expr.args.get("params")
                    if isinstance(params, exp.IndexParameters):
                        using = params.args.get("using")
                        if using is not None:
                            details["using"] = str(using.name or using.sql(dialect=dialect)).lower()
                        where = params.args.get("where")
                        if where is not None:
                            where_expr = where.this if isinstance(where, exp.Where) else where
                            details["where"] = (
                                where_expr.sql(dialect=dialect) if isinstance(where_expr, exp.Expression) else str(where_expr)
                            )
                        include = params.args.get("include")
                        if include:
                            details["include_columns"] = _names_from_expressions(include)
                        terms = _index_terms(index_expr, dialect)
                        if terms:
                            details["index_terms"] = terms
                        expressions = [
                            term["expression"]
                            for term in terms
                            if term.get("kind") == "expression"
                        ]
                        if expressions:
                            details["index_expressions"] = expressions
                        storage: dict[str, str] = {}
                        for prop in params.args.get("with_storage") or []:
                            if isinstance(prop, exp.Property):
                                storage[_normalize_ident(prop.name)] = prop.args.get("value").sql(dialect=dialect) if isinstance(prop.args.get("value"), exp.Expression) else str(prop.args.get("value"))
                        if storage:
                            details["storage_parameters"] = storage
                changes.append(
                    SchemaChange(
                        "create_index",
                        table_name,
                        columns,
                        index=index_name,
                        raw=raw_sql,
                        details=details,
                    )
                )
                continue

            if kind == "VIEW":
                name = _normalize_ident(tree.this.name) if isinstance(tree.this, (exp.Table, exp.Schema)) and tree.this.name else None
                props = _property_expressions(tree)
                materialized = any(type(p).__name__ == "MaterializedProperty" for p in props)
                definition_expr = tree.args.get("expression")
                definition = definition_expr.sql(dialect=dialect) if isinstance(definition_expr, exp.Expression) else ""
                depends_on = sorted(
                    {
                        _normalize_ident(t.name)
                        for t in (definition_expr.find_all(exp.Table) if isinstance(definition_expr, exp.Expression) else [])
                        if t.name
                    }
                )
                changes.append(
                    SchemaChange(
                        "create_materialized_view" if materialized else "create_view",
                        name,
                        raw=tree.sql(dialect=dialect),
                        details={
                            "materialized": materialized,
                            "if_not_exists": bool(tree.args.get("exists")),
                            "replace": bool(tree.args.get("replace")),
                            "definition": definition,
                            "depends_on": depends_on,
                        },
                    )
                )
                continue

            if kind == "SEQUENCE":
                name = _normalize_ident(tree.this.name) if isinstance(tree.this, (exp.Table, exp.Schema)) and tree.this.name else None
                seq_details: dict[str, Any] = {
                    "if_not_exists": bool(tree.args.get("exists")),
                    "start": None,
                    "increment": None,
                    "minvalue": None,
                    "maxvalue": None,
                    "cycle": False,
                }
                for prop in _property_expressions(tree):
                    if type(prop).__name__ == "SequenceProperties":
                        for key, attr in (
                            ("start", "start"),
                            ("increment", "increment"),
                            ("minvalue", "minvalue"),
                            ("maxvalue", "maxvalue"),
                        ):
                            value = prop.args.get(attr)
                            if isinstance(value, exp.Expression):
                                seq_details[key] = value.sql(dialect=dialect)
                            elif value is not None:
                                seq_details[key] = str(value)
                        cycle = prop.args.get("cycle")
                        seq_details["cycle"] = bool(cycle) if cycle is not None else False
                changes.append(
                    SchemaChange("create_sequence", name, raw=tree.sql(dialect=dialect), details=seq_details)
                )
                continue

            if kind == "TYPE":
                name = _normalize_ident(tree.this.name) if isinstance(tree.this, (exp.Table, exp.Schema)) and tree.this.name else None
                expression_expr = tree.args.get("expression")
                expression_sql = expression_expr.sql(dialect=dialect) if isinstance(expression_expr, exp.Expression) else ""
                enum_values: list[str] = []
                if expression_sql.upper().startswith("ENUM"):
                    enum_values = re.findall(r"'((?:[^']|'')*)'", expression_sql)
                changes.append(
                    SchemaChange(
                        "create_type",
                        name,
                        raw=tree.sql(dialect=dialect),
                        details={"kind": "enum" if enum_values else "other", "values": enum_values, "definition": expression_sql},
                    )
                )
                continue

            table_expr = tree.this
            table_name = None
            columns = set()
            column_types: dict[str, str] = {}
            column_details: dict[str, dict[str, Any]] = {}
            constraints: set[str] = set()
            constraint_details: list[dict[str, Any]] = []
            partition_by: Optional[str] = None
            partition_of: Optional[str] = None
            partition_bound: Optional[str] = None
            inherits: list[str] = []
            for prop in _property_expressions(tree):
                prop_type = type(prop).__name__
                if prop_type == "PartitionedByProperty":
                    partition_by = prop.this.sql(dialect=dialect) if isinstance(prop.this, exp.Expression) else str(prop.this)
                elif prop_type == "PartitionedOfProperty":
                    parent = prop.this
                    if isinstance(parent, exp.Table) and parent.name:
                        partition_of = _normalize_ident(parent.name)
                    bound = prop.args.get("expression")
                    if isinstance(bound, exp.Expression):
                        partition_bound = bound.sql(dialect=dialect)
                elif prop_type == "InheritsProperty":
                    inherits = _names_from_expressions(prop.expressions)
            if isinstance(table_expr, exp.Schema):
                table_name = _normalize_ident(table_expr.this.name) if isinstance(table_expr.this, exp.Table) else None
                for col_def in table_expr.expressions:
                    if isinstance(col_def, exp.ColumnDef):
                        col_name = _normalize_ident(col_def.name)
                        columns.add(col_name)
                        cdetail, labels, inline_details = _column_def_details(col_def, dialect)
                        constraints |= labels
                        column_types[col_name] = cdetail["type"]
                        column_details[col_name] = {k: v for k, v in cdetail.items() if k != "name"}
                        if cdetail.get("not_null"):
                            constraints.add("not_null")
                        constraint_details.extend(inline_details)
                    elif isinstance(col_def, exp.Expression):
                        label = _constraint_label(col_def)
                        if label:
                            constraints.add(label)
                        cdetail = _constraint_detail(col_def, dialect)
                        if cdetail is not None:
                            constraint_details.append(cdetail)
                            cdetail_kind = cdetail.get("kind")
                            if cdetail_kind and label and label != cdetail_kind:
                                constraints.add(cdetail_kind)
            elif isinstance(table_expr, exp.Table):
                table_name = _normalize_ident(table_expr.name)
            if kind == "TABLE":
                table_details: dict[str, Any] = {
                    "if_not_exists": bool(tree.args.get("exists")),
                    "column_types": column_types,
                    "column_details": column_details,
                    "constraint_details": constraint_details,
                }
                if partition_by:
                    table_details["partition_by"] = partition_by
                if partition_of:
                    table_details["partition_of"] = partition_of
                if partition_bound:
                    table_details["partition_bound"] = partition_bound
                if inherits:
                    table_details["inherits"] = inherits
                select_expr = tree.args.get("expression")
                if isinstance(select_expr, (exp.Select, exp.Union, exp.Subquery)):
                    table_details["as_select"] = select_expr.sql(dialect=dialect)
                    table_details["depends_on"] = sorted(
                        {
                            _normalize_ident(source.name)
                            for source in select_expr.find_all(exp.Table)
                            if source.name
                        }
                    )
                changes.append(
                    SchemaChange(
                        "create_table",
                        table_name,
                        columns,
                        raw=tree.sql(dialect=dialect),
                        constraints=constraints,
                        details=table_details,
                    )
                )
            continue

        if isinstance(tree, exp.Alter):
            alter_kind = (tree.args.get("kind") or "").upper()
            table_name = _normalize_ident(tree.this.name) if isinstance(tree.this, exp.Table) else None
            if alter_kind == "INDEX" and table_name:
                for action in tree.args.get("actions", []):
                    if isinstance(action, _ALTER_RENAME_TYPES):
                        new_name = _normalize_ident(action.this.name) if isinstance(action.this, exp.Table) else ""
                        changes.append(
                            SchemaChange(
                                "rename_index",
                                None,
                                index=table_name,
                                raw=tree.sql(dialect=dialect),
                                details={"from": table_name, "to": new_name},
                            )
                        )
                continue
            columns = set()
            constraints = set()
            details = {
                "added_columns": [],
                "added_column_types": {},
                "added_column_details": {},
                "dropped_columns": [],
                "type_changes": {},
                "added_constraints": [],
                "dropped_constraints": [],
                "constraint_details": [],
                "column_changes": {},
            }

            def _column_change(col: str, change: dict[str, Any]) -> None:
                details["column_changes"].setdefault(col, []).append(change)

            extra_changes: list[SchemaChange] = []
            for action in tree.args.get("actions", []):
                if isinstance(action, exp.ColumnDef):
                    col = _normalize_ident(action.name)
                    columns.add(col)
                    details["added_columns"].append(col)
                    cdetail, labels, inline_details = _column_def_details(action, dialect)
                    details["added_column_types"][col] = cdetail["type"]
                    details["added_column_details"][col] = {k: v for k, v in cdetail.items() if k != "name"}
                    for label in labels:
                        constraints.add(label)
                    details["constraint_details"].extend(inline_details)
                    if cdetail.get("generated") is not None:
                        _column_change(col, {"action": "add_generated", "expression": cdetail["generated"]})
                    if cdetail.get("default") is not None:
                        _column_change(col, {"action": "set_default", "default": cdetail["default"]})
                    if cdetail.get("not_null"):
                        constraints.add("not_null")
                elif isinstance(action, exp.AlterColumn):
                    col = _normalize_ident(action.name)
                    columns.add(col)
                    dtype = action.args.get("dtype")
                    if dtype not in (None, False):
                        type_sql = dtype.sql(dialect=dialect) if isinstance(dtype, exp.Expression) else str(dtype)
                        details["type_changes"][col] = type_sql
                        _column_change(col, {"action": "type_changed", "to": type_sql})
                    if "allow_null" in action.args and action.args.get("allow_null") is not None:
                        if action.args.get("allow_null") is False:
                            details["column_changes"].setdefault(col, [])
                            _column_change(col, {"action": "set_not_null"})
                            constraints.add("not_null")
                        else:
                            _column_change(col, {"action": "drop_not_null"})
                    if "default" in action.args and action.args.get("default") is not None:
                        default_expr = action.args.get("default")
                        default_sql = default_expr.sql(dialect=dialect) if isinstance(default_expr, exp.Expression) else str(default_expr)
                        _column_change(col, {"action": "set_default", "default": default_sql})
                    elif action.args.get("drop") and dtype in (None, False) and "allow_null" not in action.args:
                        _column_change(col, {"action": "drop_default"})
                elif isinstance(action, _ADD_CONSTRAINT_TYPES):
                    for constraint in action.expressions:
                        label = _constraint_label(constraint) or "constraint"
                        constraints.add(label)
                        details["added_constraints"].append(label)
                        cdetail = _constraint_detail(constraint, dialect)
                        constraint_columns: set[str] = set(
                            (cdetail or {}).get("columns") or []
                        )
                        if not constraint_columns:
                            constraint_columns = {
                                _normalize_ident(col.name) for col in constraint.find_all(exp.Column) if col.name
                            }
                        if cdetail is not None:
                            details["constraint_details"].append(cdetail)
                            kind = cdetail.get("kind")
                            if kind and kind != label:
                                constraints.add(kind)
                        columns |= constraint_columns
                        extra_changes.append(
                            SchemaChange(
                                "add_constraint",
                                table_name,
                                constraint_columns,
                                raw=action.sql(dialect=dialect),
                                constraints={label},
                                details={**(cdetail or {}), "added_constraints": [label]},
                            )
                        )
                elif isinstance(action, exp.Drop):
                    action_kind = (action.args.get("kind") or "").upper()
                    targets = [t for t in (action.args.get("tables") or []) if isinstance(t, (exp.Column, exp.Table)) and t.name]
                    if isinstance(action.this, (exp.Column, exp.Table)) and action.this.name:
                        targets.append(action.this)
                    for target in targets:
                        name = _normalize_ident(target.name)
                        if action_kind == "COLUMN":
                            columns.add(name)
                            details["dropped_columns"].append(name)
                        elif "CONSTRAINT" in action_kind:
                            constraints.add(name)
                            details["dropped_constraints"].append(name)
                            extra_changes.append(
                                SchemaChange(
                                    "drop_constraint",
                                    table_name,
                                    raw=action.sql(dialect=dialect),
                                    constraints={name},
                                )
                            )
                elif isinstance(action, _RENAME_COLUMN_TYPES):
                    old = _normalize_ident(action.this.name) if action.this is not None else ""
                    new = _normalize_ident(action.args["to"].name) if action.args.get("to") is not None else ""
                    extra_changes.append(
                        SchemaChange(
                            "rename_column",
                            table_name,
                            columns={old} if old else set(),
                            raw=action.sql(dialect=dialect),
                            details={"to": new},
                        )
                    )
                elif isinstance(action, _ALTER_RENAME_TYPES):
                    new_table = _normalize_ident(action.this.name) if isinstance(action.this, exp.Table) else ""
                    extra_changes.append(
                        SchemaChange(
                            "rename_table",
                            table_name,
                            raw=action.sql(dialect=dialect),
                            details={"to": new_table},
                        )
                    )
            if columns or constraints or details["column_changes"] or not extra_changes:
                changes.append(
                    SchemaChange(
                        "alter_table",
                        table_name,
                        columns,
                        raw=tree.sql(dialect=dialect),
                        constraints=constraints,
                        details=details,
                    )
                )
            changes.extend(extra_changes)
        elif isinstance(tree, exp.Drop):
            kind = (tree.args.get("kind") or "").upper()
            materialized = bool(tree.args.get("materialized"))
            targets = [t for t in (tree.args.get("tables") or []) if isinstance(t, exp.Table) and t.name]
            if isinstance(tree.this, exp.Table) and tree.this.name:
                targets.append(tree.this)
            for target in targets:
                name = _normalize_ident(target.name)
                raw_sql = tree.sql(dialect=dialect)
                if kind == "TABLE":
                    changes.append(SchemaChange("drop_table", name, raw=raw_sql))
                elif "INDEX" in kind:
                    changes.append(
                        SchemaChange(
                            "drop_index",
                            None,
                            index=name,
                            raw=raw_sql,
                            details={"if_exists": bool(tree.args.get("exists")), "concurrently": bool(tree.args.get("concurrently"))},
                        )
                    )
                elif "VIEW" in kind:
                    changes.append(
                        SchemaChange(
                            "drop_materialized_view" if materialized else "drop_view",
                            name,
                            raw=raw_sql,
                            details={"if_exists": bool(tree.args.get("exists")), "cascade": bool(tree.args.get("cascade"))},
                        )
                    )
                elif "SEQUENCE" in kind:
                    changes.append(
                        SchemaChange(
                            "drop_sequence",
                            name,
                            raw=raw_sql,
                            details={"if_exists": bool(tree.args.get("exists")), "cascade": bool(tree.args.get("cascade"))},
                        )
                    )
                elif kind == "TYPE":
                    changes.append(SchemaChange("drop_type", name, raw=raw_sql))
        elif isinstance(tree, exp.Index):
            # Fallback for DROP INDEX parsed as Index node
            changes.append(SchemaChange("drop_index", None, index=tree.name, raw=tree.sql(dialect=dialect)))
    return changes


def _index_columns(index_expr: exp.Index) -> set[str]:
    """Extract plain column names from a ``CREATE INDEX`` definition."""
    return set(_index_columns_ordered(index_expr))


def _index_terms(index_expr: exp.Index, dialect: str = DEFAULT_DIALECT) -> list[dict[str, Any]]:
    """Extract index key terms in order, distinguishing columns from expressions."""
    terms: list[dict[str, Any]] = []
    params = index_expr.args.get("params")
    raw_columns = params.args.get("columns") if isinstance(params, exp.IndexParameters) else None
    for ordered in raw_columns or []:
        desc = False
        nulls_first: Optional[bool] = None
        if isinstance(ordered, exp.Ordered):
            expr = ordered.this
            desc = bool(ordered.args.get("desc"))
            nulls_first = ordered.args.get("nulls_first")
            if nulls_first is None:
                nulls_first = bool(desc)
        else:
            expr = ordered
        opclass: Optional[str] = None
        inner = expr
        if isinstance(expr, exp.Opclass):
            opclass_expr = expr.args.get("expression")
            if isinstance(opclass_expr, exp.Expression):
                opclass = opclass_expr.sql(dialect=dialect)
            inner = expr.this
        if isinstance(inner, exp.Column) and inner.name:
            terms.append(
                {
                    "kind": "column",
                    "column": _normalize_ident(inner.name),
                    "expression": _normalize_ident(inner.name),
                    "desc": desc,
                    "nulls_first": nulls_first,
                    "opclass": opclass,
                }
            )
        elif isinstance(inner, exp.Expression):
            terms.append(
                {
                    "kind": "expression",
                    "column": None,
                    "expression": inner.sql(dialect=dialect),
                    "desc": desc,
                    "nulls_first": nulls_first,
                    "opclass": opclass,
                }
            )
    return terms


def _index_columns_ordered(index_expr: exp.Index) -> list[str]:
    """Extract plain index columns in declaration order.

    Expression terms (for example ``lower(email)``) are intentionally not
    reported as plain columns; they are surfaced through ``index_expressions``.
    """
    columns: list[str] = []
    params = index_expr.args.get("params")
    raw_columns = params.args.get("columns") if isinstance(params, exp.IndexParameters) else None
    for ordered in raw_columns or []:
        expr = ordered.this if isinstance(ordered, exp.Ordered) else ordered
        if isinstance(expr, exp.Opclass):
            expr = expr.this
        if isinstance(expr, exp.Column) and expr.name:
            name = _normalize_ident(expr.name)
            if name not in columns:
                columns.append(name)
    return columns


def _index_name(tree: exp.Create) -> Optional[str]:
    index = tree.this if isinstance(tree.this, exp.Index) else tree.args.get("index")
    if isinstance(index, exp.Index):
        return index.name
    return None
