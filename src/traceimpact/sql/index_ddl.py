"""Parsing and safety validation for ``CREATE INDEX`` statements.

The index advisor generates index DDL and the PostgreSQL adapter passes it to
HypoPG. HypoPG's ``hypopg_create_index`` accepts a regular ``CREATE INDEX``
statement and only supports a subset of access methods; passing unsupported
methods (for example GIN/GiST/SP-GiST) can crash the backend on some HypoPG
versions. This module performs strict single-statement validation before any
DDL is handed to HypoPG.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from traceimpact.sql.parser import parse_sql, split_sql_statements

# Access methods supported by HypoPG (official documentation/source).
HYPOPG_SUPPORTED_METHODS = frozenset({"btree", "brin", "hash", "bloom"})
# Methods TraceImpact knows about but HypoPG cannot model.
_HYPOPG_UNSUPPORTED_KNOWN = frozenset({"gin", "gist", "spgist"})
_METHOD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class ParsedIndexDDL:
    ddl: str
    table: Optional[str]
    method: str
    name: Optional[str] = None
    columns: list[str] = field(default_factory=list)
    expressions: list[str] = field(default_factory=list)
    predicate: Optional[str] = None
    unique: bool = False


def parse_index_ddl(ddl: str) -> ParsedIndexDDL:
    """Parse and validate a single ``CREATE [UNIQUE] INDEX`` statement.

    Raises :class:`ValueError` with a user-facing reason when the input is not
    a single, well-formed ``CREATE INDEX`` statement.
    """
    text = (ddl or "").strip()
    if not text:
        raise ValueError("Index DDL is empty.")
    try:
        statements = split_sql_statements(text)
    except Exception as exc:  # pragma: no cover - defensive parser failure
        raise ValueError(f"Could not split index DDL: {exc}") from None
    if len(statements) != 1:
        raise ValueError("Index DDL must contain exactly one SQL statement.")
    stmt_sql = statements[0].sql.strip()
    if not stmt_sql:
        raise ValueError("Index DDL is empty.")
    tree = parse_sql(stmt_sql)
    if tree is None:
        raise ValueError("Index DDL could not be parsed as SQL.")
    if isinstance(tree, exp.Block) or tree.find(exp.Semicolon) is not None:
        raise ValueError("Index DDL must contain exactly one statement.")
    if not isinstance(tree, exp.Create) or str(tree.args.get("kind") or "").upper() != "INDEX":
        raise ValueError("Index DDL must be a CREATE [UNIQUE] INDEX statement.")
    index = tree.this
    if not isinstance(index, exp.Index):
        raise ValueError("Index DDL must be a CREATE [UNIQUE] INDEX statement.")
    if tree.args.get("concurrently") or index.args.get("concurrently"):
        raise ValueError("CREATE INDEX CONCURRENTLY is not supported for index DDL parsing/hypothetical indexes.")
    if tree.args.get("exists"):
        raise ValueError("CREATE INDEX IF NOT EXISTS is not supported here; supply a concrete index definition.")

    params = index.args.get("params")
    method = "btree"
    if params is not None:
        using = params.args.get("using")
        if using is not None:
            method = str(getattr(using, "name", using) or "").lower()
    if not _METHOD_RE.match(method):
        raise ValueError(f"Invalid index access method: {method!r}")

    table_node = index.args.get("table")
    if isinstance(table_node, exp.Table):
        table = (table_node.name or "").strip('"').lower() or None
    else:
        table = None
    if not table:
        raise ValueError("Index DDL does not name a target table.")

    name_node = index.args.get("this")
    name: Optional[str] = None
    if isinstance(name_node, exp.Identifier):
        name = (name_node.name or "").strip('"')

    columns: list[str] = []
    expressions: list[str] = []
    if params is not None:
        raw_columns = params.args.get("columns") or []
        if not raw_columns:
            raise ValueError("Index DDL does not define any index columns/expressions.")
        for item in raw_columns:
            node = item.this if isinstance(item, exp.Ordered) else item
            # Unwrap opclasses to the underlying expression for display/columns.
            if isinstance(node, exp.Opclass):
                node = node.this
            expr_sql = node.sql(dialect="postgres").strip()
            if not expr_sql:
                continue
            is_simple_column = isinstance(node, exp.Column) and not node.table
            if is_simple_column:
                col_name = (node.name or "").strip('"').lower()
                if col_name:
                    columns.append(col_name)
            else:
                expressions.append(expr_sql)
                for col in node.find_all(exp.Column):
                    col_name = (col.name or "").strip('"').lower()
                    if col_name and col_name not in columns:
                        columns.append(col_name)

    predicate: Optional[str] = None
    if params is not None:
        where = params.args.get("where")
        if isinstance(where, exp.Where) and where.this is not None:
            predicate = where.this.sql(dialect="postgres").strip() or None

    return ParsedIndexDDL(
        ddl=stmt_sql.rstrip(";").strip(),
        table=table,
        method=method,
        name=name,
        columns=columns,
        expressions=expressions,
        predicate=predicate,
        unique=bool(tree.args.get("unique")),
    )


def validate_hypothetical_index_ddl(ddl: str) -> ParsedIndexDDL:
    """Validate DDL for HypoPG; raises ``ValueError`` on unsafe/unsupported input."""
    parsed = parse_index_ddl(ddl)
    if parsed.method not in HYPOPG_SUPPORTED_METHODS:
        if parsed.method in _HYPOPG_UNSUPPORTED_KNOWN:
            raise ValueError(
                f"HypoPG does not support the '{parsed.method}' access method "
                "(supported: btree, brin, hash, bloom)."
            )
        raise ValueError(
            f"Unsupported access method '{parsed.method}' for HypoPG "
            "(supported: btree, brin, hash, bloom)."
        )
    return parsed
