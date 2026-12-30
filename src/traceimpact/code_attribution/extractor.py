"""Code-to-query attribution: find SQL embedded in application source code.

The Python extractor walks the AST and recognises common access patterns:

* raw DB-API execution: ``cursor.execute("SELECT ...")`` / ``conn.execute(...)``
* SQLAlchemy: ``text("SELECT ...")``, ``session.execute(text(...))`` and ORM
  builder chains (``select(Order).where(...).order_by(...).limit(...)``)
* Django: ``Model.objects.raw("SELECT ...")``, ``connection.cursor().execute(...)``
  and manager / QuerySet chains (``Order.objects.filter(...).order_by(...)[:20]``)
* TraceImpact query tags in SQL comments: ``/* traceimpact:qid=<id> */``

ORM builder calls are reconstructed into a representative PostgreSQL query so
they can be fingerprinted and matched to benchmark queries (with the usual
caveat that ORM defaults such as column lists and table names are inferred).

The C# extractor recognises Entity Framework Core raw SQL
(``FromSqlRaw`` / ``FromSqlInterpolated`` / ``ExecuteSql*``) and LINQ query
chains (``context.Orders.Where(...).OrderBy(...).Take(...)``) and reconstructs
representative SQL the same way.

Each discovered query is linked to its file, line, enclosing function/class and
a fingerprint that matches the SQL fingerprint used for plans and baselines.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Iterable, Optional

from traceimpact.models.query import ExtractedQuery
from traceimpact.sql.parser import extract_comment_qid, fingerprint_sql

_SQL_START_RE = re.compile(
    r"^\s*(?:\/\*.*?\*\/\s*)*(?:--[^\n]*\n\s*)*(SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b",
    re.IGNORECASE | re.DOTALL,
)
_SQL_KEYWORD_RE = re.compile(
    r"\b(FROM|INTO|SET|VALUES|TABLE|WHERE|JOIN|LIMIT|SELECT|WITH|RETURNING|ON|AS)\b",
    re.IGNORECASE,
)
# Punctuation / literals that are typical of SQL but not of English prose.
_SQL_STRUCTURE_RE = re.compile(r"[*=(),;]|'\w|\"\w|\b\d+\b")
_QID_RE = re.compile(r"(?:traceimpact|planguard):qid=([A-Za-z0-9_\-:.]+)")

_SA_CHAIN_METHODS = {
    "filter",
    "filter_by",
    "where",
    "join",
    "outerjoin",
    "order_by",
    "limit",
    "offset",
    "group_by",
    "having",
    "distinct",
}
_DJANGO_QS_METHODS = {
    "all",
    "filter",
    "exclude",
    "order_by",
    "values",
    "values_list",
    "only",
    "defer",
    "get",
    "first",
    "last",
    "count",
    "exists",
    "distinct",
    "select_related",
    "prefetch_related",
    "annotate",
    "reverse",
    "none",
}


class _PythonExtractor(ast.NodeVisitor):
    def __init__(self, source_file: str, source_lines: list[str]) -> None:
        self.source_file = source_file
        self.source_lines = source_lines
        self.results: list[ExtractedQuery] = []
        self._class_stack: list[str] = []
        self._func_stack: list[str] = []
        self._seen: set[tuple[int, str]] = set()
        self.parents: dict[ast.AST, ast.AST] = {}

    # -- context -----------------------------------------------------------
    def _context(self) -> tuple[Optional[str], Optional[str]]:
        cls = self._class_stack[-1] if self._class_stack else None
        func = self._func_stack[-1] if self._func_stack else None
        return cls, func

    def _add(
        self,
        node: ast.AST,
        *,
        sql: Optional[str],
        kind: str,
        description: str = "",
        orm: Optional[str] = None,
        model: Optional[str] = None,
        table: Optional[str] = None,
    ) -> None:
        line = getattr(node, "lineno", 0)
        key = (line, sql or description)
        if key in self._seen:
            return
        self._seen.add(key)
        cls, func = self._context()
        comment_qid = extract_comment_qid(sql) if sql else None
        if comment_qid is None:
            comment_qid = self._nearby_qid(line)
        fingerprint = fingerprint_sql(sql) if sql else None
        self.results.append(
            ExtractedQuery(
                id=f"{self.source_file}:{line}",
                sql=sql,
                description=description,
                source_file=self.source_file,
                source_line=line,
                language="python",
                kind=kind,
                orm=orm,
                fingerprint=fingerprint,
                comment_qid=comment_qid,
                model=model,
                table=table,
                function=func,
                class_name=cls,
            )
        )

    def _nearby_qid(self, line: int) -> Optional[str]:
        """Look for a ``# traceimpact:qid=<id>`` comment on the line or just above."""
        for offset in (0, -1, -2):
            idx = line - 1 + offset
            if 0 <= idx < len(self.source_lines):
                match = _QID_RE.search(self.source_lines[idx])
                if match:
                    return match.group(1)
        return None

    def _is_chained_receiver(self, node: ast.Call) -> bool:
        """True when this call is an intermediate link of a longer chain.

        The outermost call (or a subscript slice) reconstructs the whole chain,
        so intermediate calls must not be recorded separately.
        """
        parent = self.parents.get(node)
        if isinstance(parent, ast.Subscript) and parent.value is node:
            return True
        if isinstance(parent, ast.Attribute) and parent.value is node:
            grand = self.parents.get(parent)
            if isinstance(grand, ast.Call) and grand.func is parent:
                return True
            if isinstance(grand, ast.Subscript) and grand.value is parent:
                return True
        return False

    # -- visitors ----------------------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_Subscript(self, node: ast.Subscript) -> None:
        # Django QuerySet slicing: ``Order.objects.filter(...)[:20]``.
        slice_node = node.slice
        if isinstance(slice_node, ast.Call):
            self.generic_visit(node)
            return
        built = _build_python_builder(node.value)
        if built is not None and built.get("orm") in {"django", "sqlalchemy"}:
            limit: Optional[int] = None
            offset: Optional[int] = None
            if isinstance(slice_node, ast.Slice):
                lower = _int_const(slice_node.lower)
                upper = _int_const(slice_node.upper)
                if upper is not None:
                    offset = lower or 0
                    limit = max(0, upper - offset)
                elif lower is not None:
                    offset = lower
            elif isinstance(slice_node, ast.Constant) and isinstance(slice_node.value, int):
                limit = 1
                offset = slice_node.value
            self._record_builder(
                node,
                built,
                extra_limit=limit,
                extra_offset=offset,
            )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func_name = _call_name(node.func) or ""
        sql = _first_string_arg(node)
        handled = False

        # cursor.execute(sql), session.execute(text(sql)), connection.execute(...)
        if func_name.endswith(".execute") or func_name == "execute":
            if sql and _looks_like_sql(sql, require_structure=False):
                self._add(node, sql=sql, kind="raw_sql", description=f"{func_name}(...)")
                handled = True
            elif node.args and isinstance(node.args[0], ast.Call):
                inner_func = _call_name(node.args[0].func) or ""
                inner_name = inner_func.rsplit(".", 1)[-1]
            else:
                inner_name = ""
            if (
                not handled
                and node.args
                and isinstance(node.args[0], ast.Call)
                and inner_name == "text"
                and not (sql and _looks_like_sql(sql, require_structure=False))
            ):
                inner = _first_string_arg(node.args[0])
                if inner and _looks_like_sql(inner, require_structure=False):
                    self._add(node, sql=inner, kind="raw_sql", orm="sqlalchemy", description="execute(text(...))")
                    handled = True

        # SQLAlchemy text("...") (including ``sa.text(...)`` aliases).
        parent = self.parents.get(node)
        parent_is_execute = (
            isinstance(parent, ast.Call)
            and (_call_name(parent.func) or "").endswith(".execute")
        )
        if parent_is_execute and (func_name in {"text", "sqlalchemy.text"} or func_name.endswith(".text")):
            # Already attributed to the enclosing execute(...) call.
            handled = True
        elif (
            (func_name in {"text", "sqlalchemy.text"} or func_name.endswith(".text"))
            and sql
            and _looks_like_sql(sql, require_structure=False)
        ):
            self._add(node, sql=sql, kind="raw_sql", orm="sqlalchemy", description="text(...)")
            handled = True

        # Django Model.objects.raw("...")
        if func_name.endswith(".raw") and sql and _looks_like_sql(sql, require_structure=False):
            model = _django_model(node.func)
            self._add(
                node,
                sql=sql,
                kind="raw_sql",
                orm="django",
                model=model,
                table=_camel_to_snake(model) if model else None,
                description="objects.raw(...)",
            )
            handled = True

        # ORM builder chains (SQLAlchemy select/query, Django QuerySet).
        if not self._is_chained_receiver(node) and not self._inside_subquery_call(node):
            built = _build_python_builder(node)
            if built is not None:
                self._record_builder(node, built)
                handled = True

        # Generic repository helpers: any call that receives a SQL string literal,
        # e.g. self._fetch("SELECT ..."), repo.query("SELECT ..."), db.all("...").
        if not handled and func_name and sql and _looks_like_sql(sql):
            self._add(node, sql=sql, kind="raw_sql", description=f"{func_name}(...)")

        self.generic_visit(node)

    def _inside_subquery_call(self, node: ast.AST) -> bool:
        """True when a builder is embedded in Subquery()/Exists() wrappers.

        Such fragments are not standalone workload queries; attributing them
        separately would overstate what the extraction covers.
        """
        parent = self.parents.get(node)
        if not isinstance(parent, ast.Call):
            return False
        name = (_call_name(parent.func) or "").rsplit(".", 1)[-1]
        return name in {"Subquery", "Exists", "subquery", "scalar_subquery", "exists"}

    def _record_builder(
        self,
        node: ast.AST,
        built: dict[str, Any],
        *,
        extra_limit: Optional[int] = None,
        extra_offset: Optional[int] = None,
    ) -> None:
        sql = built.get("sql")
        if extra_limit is not None or extra_offset is not None:
            base = built.get("base_sql") or sql or ""
            clauses = [base]
            if extra_offset is not None and extra_offset > 0:
                clauses.append(f"OFFSET {extra_offset}")
            if extra_limit is not None:
                clauses.append(f"LIMIT {extra_limit}")
            if built.get("terminal") == "exists":
                sql = base
            else:
                sql = " ".join(clauses)
        if not sql:
            # Keep model metadata even when generation was not possible.
            if not built.get("model"):
                return
        self._add(
            node,
            sql=sql,
            kind="orm_builder",
            orm=built.get("orm"),
            model=built.get("model"),
            table=built.get("table"),
            description=built.get("description", "orm builder"),
        )


# ---------------------------------------------------------------------------
# ORM builder reconstruction (Python)
# ---------------------------------------------------------------------------


def _int_const(node: Optional[ast.AST]) -> Optional[int]:
    if isinstance(node, ast.Constant) and isinstance(node.value, int) and not isinstance(node.value, bool):
        return node.value
    return None


def _unwrap_chain(node: ast.Call) -> list[ast.Call]:
    calls: list[ast.Call] = []
    cur: Any = node
    while isinstance(cur, ast.Call):
        calls.append(cur)
        if isinstance(cur.func, ast.Attribute):
            cur = cur.func.value
        else:
            break
    calls.reverse()
    return calls


def _django_objects_model(node: ast.AST) -> Optional[str]:
    """Return ``Model`` for a ``Model.objects`` / default-manager attribute."""
    if isinstance(node, ast.Attribute) and node.attr in {"objects", "_default_manager", "manager"}:
        name = None
        if isinstance(node.value, ast.Name):
            name = node.value.id
        elif isinstance(node.value, ast.Attribute):
            name = node.value.attr
        if name and name[0].isupper():
            return name
    return None


def _sa_model_from_expr(node: ast.AST) -> tuple[Optional[str], Optional[str]]:
    """Return (model, column) from an expression such as ``Order`` or ``Order.id``."""
    if isinstance(node, ast.Name):
        return node.id, None
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name):
            return node.value.id, node.attr
        if isinstance(node.value, ast.Attribute):
            inner_model, inner_col = _sa_model_from_expr(node.value)
            col = f"{inner_col}.{node.attr}" if inner_col else node.attr
            return inner_model, col
    return None, None


def _build_python_builder(node: ast.Call) -> Optional[dict[str, Any]]:
    """Reconstruct a representative SQL query for ORM builder chains."""
    calls = _unwrap_chain(node)
    if not calls:
        return None
    root = calls[0]
    root_name = _call_name(root.func) or ""

    # --- SQLAlchemy: session.query(Model) / select(Model) ---
    sa_model: Optional[str] = None
    root_kind: Optional[str] = None
    if root_name in {"select", "sqlalchemy.select"}:
        if root.args:
            sa_model, _ = _sa_model_from_expr(root.args[0])
        if sa_model is None:
            # ``select(func.count()).select_from(Order)`` names the model later.
            for call in calls[1:]:
                if _chain_method_name(call) == "select_from" and call.args:
                    sa_model, _ = _sa_model_from_expr(call.args[0])
                    if sa_model:
                        break
        root_kind = "select"
    elif root_name.endswith(".query") and root.args:
        sa_model, _ = _sa_model_from_expr(root.args[0])
        root_kind = "query"

    if sa_model and root_kind:
        outer_methods = [_chain_method_name(call) for call in calls[1:]]
        if any(m is not None and m not in _SA_CHAIN_METHODS for m in outer_methods):
            # Not a pure builder chain; still record the root chain up to the
            # last builder method so unknown helpers don't lose attribution.
            pass
        return _build_sqlalchemy(root, calls, sa_model, root_kind)

    # --- Django: Model.objects.filter(...).order_by(...) ---
    if isinstance(root.func, ast.Attribute):
        attr = root.func.attr
        model = _django_objects_model(root.func.value)
        if model and attr in _DJANGO_QS_METHODS:
            return _build_django(calls, model)
        # Root call may be a manager alias e.g. Model.active.filter(...)
        if attr in _DJANGO_QS_METHODS and isinstance(root.func.value, ast.Attribute):
            manager_model = _django_manager_model(root.func.value)
            if manager_model:
                return _build_django(calls, manager_model)
    return None


def _django_manager_model(node: ast.Attribute) -> Optional[str]:
    """Recognise ``Model.<custom_manager>`` such as ``Order.active``."""
    if isinstance(node.value, ast.Name) and node.value.id[:1].isupper():
        return node.value.id
    return None


def _chain_method_name(call: ast.Call) -> Optional[str]:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _py_literal(node: ast.AST, *, model: Optional[str] = None) -> Optional[str]:
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None:
            return "NULL"
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        if isinstance(value, (int, float)):
            return repr(value)
        if isinstance(value, str):
            return "'" + value.replace("'", "''") + "'"
        return None
    if isinstance(node, (ast.List, ast.Tuple)):
        parts = [_py_literal(item) for item in node.elts]
        if any(part is None for part in parts):
            return None
        return "(" + ", ".join(part for part in parts if part is not None) + ")"
    if isinstance(node, ast.Name):
        return f":{node.id}"
    if isinstance(node, ast.Attribute):
        # Model.column or Enum.Value; keep a parameter placeholder for columns.
        if isinstance(node.value, ast.Name) and (model is None or node.value.id != model):
            return f":{node.attr}"
        if isinstance(node.value, ast.Name):
            return f":{node.attr}"
    if isinstance(node, ast.Call):
        name = _call_name(node.func) or ""
        if name.endswith("now") or name.endswith("utcnow"):
            return "NOW()"
        if name in {"func.count"} or name.endswith(".count"):
            return "COUNT(*)"
        if name in {"func.coalesce"} and node.args:
            parts = [_py_literal(arg, model=model) for arg in node.args]
            if all(p is not None for p in parts):
                return "COALESCE(" + ", ".join(p for p in parts if p) + ")"
    return None


def _sa_ref(node: ast.AST, model: str) -> Optional[str]:
    if isinstance(node, ast.Attribute):
        return f'"{node.attr}"'
    if isinstance(node, ast.Name) and node.id != model:
        return f'"{node.id}"'
    return None


def _sqlalchemy_expr(node: ast.AST, model: str) -> Optional[str]:
    if isinstance(node, ast.BoolOp):
        joiner = " AND " if isinstance(node.op, ast.And) else " OR "
        parts = [_sqlalchemy_expr(value, model) for value in node.values]
        valid = [p for p in parts if p]
        if not valid:
            return None
        return ("(" + joiner.join(valid) + ")") if len(valid) > 1 else valid[0]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _sqlalchemy_expr(node.operand, model)
        return f"NOT ({inner})" if inner else None
    if isinstance(node, ast.Compare):
        left = node.left
        # Column.in_([...]) appears as a Call, handled below. Aggregates such
        # as func.sum(Order.total) > 100 are translated via _sa_column.
        left_sql = _sa_ref(left, model) if not isinstance(left, ast.Call) else _sa_column(left, model)
        if left_sql is None:
            return None
        parts: list[str] = []
        current = left_sql
        for op, comparator in zip(node.ops, node.comparators):
            if (
                isinstance(comparator, ast.Attribute)
                and isinstance(comparator.value, ast.Name)
                and comparator.value.id[:1].isupper()
            ):
                literal: Optional[str] = f'"{comparator.attr}"'
            elif isinstance(comparator, ast.Call):
                literal = _sa_column(comparator, model)
            else:
                literal = _py_literal(comparator, model=model)
            if literal is None:
                return None
            if isinstance(op, ast.Eq):
                parts.append(f"{current} IS NULL" if literal == "NULL" else f"{current} = {literal}")
            elif isinstance(op, ast.NotEq):
                parts.append(f"{current} IS NOT NULL" if literal == "NULL" else f"{current} <> {literal}")
            elif isinstance(op, ast.Lt):
                parts.append(f"{current} < {literal}")
            elif isinstance(op, ast.LtE):
                parts.append(f"{current} <= {literal}")
            elif isinstance(op, ast.Gt):
                parts.append(f"{current} > {literal}")
            elif isinstance(op, ast.GtE):
                parts.append(f"{current} >= {literal}")
            elif isinstance(op, ast.In):
                parts.append(f"{current} IN {literal}")
            elif isinstance(op, ast.NotIn):
                parts.append(f"{current} NOT IN {literal}")
            else:
                return None
        return " AND ".join(parts) if parts else None
    if isinstance(node, ast.Call):
        func = node.func
        call_name = (_call_name(func) or "").rsplit(".", 1)[-1]
        if call_name in {"and_", "or_", "not_"}:
            parts = [_sqlalchemy_expr(arg, model) for arg in node.args]
            if not parts or any(part is None for part in parts):
                return None
            resolved = [part for part in parts if part is not None]
            if call_name == "not_":
                if len(resolved) != 1:
                    return None
                return f"NOT ({resolved[0]})"
            joiner = " AND " if call_name == "and_" else " OR "
            joined = joiner.join(resolved)
            return f"({joined})" if len(resolved) > 1 else resolved[0]
        if isinstance(func, ast.Attribute):
            attr = func.attr
            col = _sa_ref(func.value, model)
            if attr in {"in_", "notin_"} and node.args:
                # Only literal lists/tuples are translated; subqueries and
                # opaque parameter sequences are refused conservatively.
                if not isinstance(node.args[0], (ast.List, ast.Tuple, ast.Set)):
                    return None
                literal = _py_literal(node.args[0], model=model)
                if col and literal:
                    return f"{col} {'NOT IN' if attr == 'notin_' else 'IN'} {literal}"
            if attr in {"is_", "isnot_"} and node.args:
                negate = attr == "isnot_"
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and arg.value is None:
                    return f"{col} IS {'NOT ' if negate else ''}NULL"
                if isinstance(arg, ast.Constant) and isinstance(arg.value, bool):
                    want = arg.value if not negate else not arg.value
                    return f"{col} IS {'TRUE' if want else 'FALSE'}"
            if attr in {"like", "ilike", "notlike", "notilike"} and node.args:
                val = _py_literal(node.args[0], model=model)
                if col and val:
                    op = "ILIKE" if "ilike" in attr else "LIKE"
                    prefix = "NOT " if attr.startswith("not") else ""
                    return f"{col} {prefix}{op} {val}"
            if attr in {"startswith", "endswith", "contains", "icontains", "istartswith", "iendswith"} and node.args:
                raw = node.args[0]
                if isinstance(raw, ast.Constant) and isinstance(raw.value, str):
                    text = raw.value
                    if attr.endswith("contains"):
                        pattern = f"%{text}%"
                    elif attr.endswith("startswith"):
                        pattern = f"{text}%"
                    else:
                        pattern = f"%{text}"
                    val = "'" + pattern.replace("'", "''") + "'"
                    op = "ILIKE" if attr.startswith("i") else "LIKE"
                    if col:
                        return f"{col} {op} {val}"
            if attr in {"asc", "desc", "nullsfirst", "nullslast", "label"}:
                return None
        # Bare function calls such as func.lower(Order.name) = ...
        return None
    return None


def _build_sqlalchemy(root: ast.Call, calls: list[ast.Call], model: str, root_kind: str) -> dict[str, Any]:
    table = _table_for_model(model)
    columns = "*"
    if root_kind == "select":
        column_args = [arg for arg in root.args if _sa_model_from_expr(arg) != (model, None)]
        rendered: list[str] = []
        for arg in column_args:
            if isinstance(arg, ast.Starred):
                rendered.append("*")
                continue
            text = _sa_column(arg, model)
            if text:
                rendered.append(text)
            else:
                # Never silently widen a projection we could not translate.
                return None
        if rendered:
            columns = ", ".join(rendered)

    select_distinct = False
    where: list[str] = []
    joins: list[str] = []
    order: list[str] = []
    group: list[str] = []
    having: list[str] = []
    limit: Optional[int] = None
    offset: Optional[int] = None
    unresolved = False

    for call in calls[1:]:
        method = _chain_method_name(call)
        if method is None:
            continue
        if method in {"scalar_subquery", "subquery", "cte", "alias"}:
            # A subquery/CTE fragment is not a standalone benchmark query and
            # its column scope cannot be reconstructed safely.
            return None
        if method in {"filter", "filter_by"}:
            for arg in call.args:
                expr = _sqlalchemy_expr(arg, model)
                if expr:
                    where.append(expr)
                else:
                    unresolved = True
            if method == "filter_by":
                for kw in call.keywords:
                    if kw.arg:
                        literal = _py_literal(kw.value, model=model)
                        if literal is not None:
                            where.append(f'"{kw.arg}" = {literal}')
                        else:
                            unresolved = True
        elif method == "where":
            for arg in call.args:
                expr = _sqlalchemy_expr(arg, model)
                if expr:
                    where.append(expr)
                else:
                    unresolved = True
        elif method in {"join", "outerjoin"} and call.args:
            target_model, _ = _sa_model_from_expr(call.args[0])
            if target_model:
                on: Optional[str] = None
                if len(call.args) > 1:
                    on = _sqlalchemy_expr(call.args[1], model)
                if not on:
                    # JOIN without a translatable ON clause would not match the
                    # real SQLAlchemy query semantics.
                    unresolved = True
                else:
                    join_sql = f"{'LEFT OUTER ' if method == 'outerjoin' else ''}JOIN {_table_for_model(target_model)} ON {on}"
                    joins.append(join_sql)
            else:
                unresolved = True
        elif method == "order_by":
            for arg in call.args:
                text = _sa_order(arg, model)
                if text:
                    order.append(text)
                else:
                    unresolved = True
        elif method == "group_by":
            for arg in call.args:
                ref = _sa_ref(arg, model)
                if ref:
                    group.append(ref)
                else:
                    unresolved = True
        elif method == "having":
            for arg in call.args:
                expr = _sqlalchemy_expr(arg, model)
                if expr:
                    having.append(expr)
                else:
                    unresolved = True
        elif method == "limit":
            if call.args:
                parsed = _int_const(call.args[0])
                if parsed is None:
                    unresolved = True
                else:
                    limit = parsed
        elif method == "offset":
            if call.args:
                parsed = _int_const(call.args[0])
                if parsed is None:
                    unresolved = True
                else:
                    offset = parsed
        elif method == "select_from":
            # Model was already resolved from select_from in _build_python_builder.
            target_model, _ = _sa_model_from_expr(call.args[0]) if call.args else (None, None)
            if target_model is None or target_model != model:
                unresolved = True
        elif method == "distinct":
            if call.args:
                unresolved = True
            else:
                select_distinct = True

    if unresolved:
        return None
    sql = _assemble_select(
        columns=columns,
        table=table,
        distinct=select_distinct,
        joins=joins,
        where=where,
        group=group,
        having=having,
        order=order,
        limit=limit,
        offset=offset,
    )
    chain_desc = "".join(
        f".{_chain_method_name(call)}(...)" for call in calls[1:] if _chain_method_name(call)
    )
    root_name = "select" if root_kind == "select" else "query"
    description = f"{root_name}({model}){chain_desc}"
    return {
        "sql": sql,
        "base_sql": sql,
        "orm": "sqlalchemy",
        "model": model,
        "table": table,
        "description": description,
    }


def _sa_column(node: ast.AST, model: str) -> Optional[str]:
    if isinstance(node, ast.Attribute):
        return f'"{node.attr}"'
    if isinstance(node, ast.Name):
        return f'"{node.id}"'
    if isinstance(node, ast.Call):
        name = _call_name(node.func) or ""
        if isinstance(node.func, ast.Attribute) and node.func.attr == "label":
            if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                inner_expr = _sa_column(node.func.value, model)
                if inner_expr:
                    return f'{inner_expr} AS "{node.args[0].value}"'
            return None
        if name.endswith("count"):
            return "COUNT(*)"
        if name.endswith(("sum", "avg", "min", "max")) and node.args:
            inner = _sa_column(node.args[0], model)
            if inner:
                return f"{name.rsplit('.', 1)[-1].upper()}({inner})"
        if name.endswith("coalesce") and node.args:
            parts = [_sa_column(arg, model) for arg in node.args]
            if all(parts):
                return "COALESCE(" + ", ".join(p for p in parts if p) + ")"
    return None


def _sa_order(node: ast.AST, model: str) -> Optional[str]:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr in {"desc", "asc"}:
            if isinstance(node.func.value, ast.Call):
                inner = _sa_column(node.func.value, model)
            else:
                inner = _sa_ref(node.func.value, model)
            return f"{inner} {attr.upper()}" if inner else None
        if attr in {"nullsfirst", "nullslast", "desc", "asc"}:
            base = _sa_order(node.func.value, model)
            if base:
                return f"{base} {'NULLS FIRST' if attr == 'nullsfirst' else 'NULLS LAST' if attr == 'nullslast' else attr.upper()}"
        if attr in {"label"}:
            return _sa_order(node.func.value, model) if isinstance(node.func.value, ast.Call) else _sa_ref(node.func.value, model)
        return _sa_column(node, model)
    if isinstance(node, ast.Call):
        return _sa_column(node, model)
    if isinstance(node, ast.Attribute):
        return _sa_ref(node, model)
    return None


def _django_lookup_sql(field: str, lookup: str, value: ast.AST) -> Optional[str]:
    col = '"id"' if field == "pk" else f'"{field}"'
    literal = _py_literal(value)
    if lookup == "isnull":
        if isinstance(value, ast.Constant) and isinstance(value.value, bool):
            return f"{col} IS {'NULL' if value.value else 'NOT NULL'}"
        return None
    if lookup in {"in", "range"}:
        if not isinstance(value, (ast.List, ast.Tuple)):
            # Subqueries, QuerySets and opaque parameter collections are not
            # approximated as single placeholders.
            return None
        if literal is None:
            return None
        if lookup == "in":
            return f"{col} IN {literal}"
        if len(value.elts) == 2:
            lo = _py_literal(value.elts[0])
            hi = _py_literal(value.elts[1])
            if lo and hi:
                return f"{col} BETWEEN {lo} AND {hi}"
        return None
    if literal is None:
        return None
    if lookup in {"contains", "icontains", "startswith", "istartswith", "endswith", "iendswith"}:
        if not (isinstance(value, ast.Constant) and isinstance(value.value, str)):
            return None
        raw = value.value
        if lookup.endswith("contains"):
            pattern = f"%{raw}%"
        elif lookup.endswith("startswith"):
            pattern = f"{raw}%"
        else:
            pattern = f"%{raw}"
        pat = "'" + pattern.replace("'", "''") + "'"
        op = "ILIKE" if lookup.startswith("i") else "LIKE"
        return f"{col} {op} {pat}"
    if lookup == "exact":
        return f"{col} IS NULL" if literal == "NULL" else f"{col} = {literal}"
    if lookup == "iexact":
        return f"LOWER({col}) = LOWER({literal})"
    if lookup in {"gt", "gte", "lt", "lte"}:
        op = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[lookup]
        return f"{col} {op} {literal}"
    if lookup == "regex":
        return f"{col} ~ {literal}"
    if lookup == "iregex":
        return f"{col} ~* {literal}"
    return None


def _django_kwargs(call: ast.Call) -> tuple[list[str], bool]:
    """Translate keyword lookups; report whether anything was unresolved."""
    clauses: list[str] = []
    unresolved = bool(call.args)  # positional Q()/F() expressions
    for kw in call.keywords:
        if not kw.arg:
            unresolved = True
            continue
        parts = kw.arg.split("__")
        field = parts[0]
        lookup = parts[-1] if len(parts) > 1 else "exact"
        if len(parts) > 2:
            # Relation traversal (e.g. customer__name__icontains) is not
            # reconstructed without schema knowledge.
            unresolved = True
            continue
        sql = _django_lookup_sql(field, lookup, kw.value)
        if sql:
            clauses.append(sql)
        else:
            unresolved = True
    return clauses, unresolved


def _build_django(calls: list[ast.Call], model: str) -> dict[str, Any]:
    table = _table_for_model(model)
    columns: Optional[str] = None
    where: list[str] = []
    order: list[str] = []
    limit: Optional[int] = None
    offset: Optional[int] = None
    distinct = False
    terminal: Optional[str] = None
    methods_used: list[str] = []
    unresolved = False
    first_method = calls[0].func.attr if isinstance(calls[0].func, ast.Attribute) else "all"
    if first_method == "none":
        return {
            "sql": f"SELECT * FROM {table} WHERE FALSE",
            "base_sql": f"SELECT * FROM {table} WHERE FALSE",
            "orm": "django",
            "model": model,
            "table": table,
            "description": f"{model}.objects.none()",
        }

    for call in calls:
        method = _chain_method_name(call)
        if method is None:
            continue
        methods_used.append(method)
        if method in {"filter", "get"}:
            clauses, missing = _django_kwargs(call)
            where.extend(clauses)
            unresolved = unresolved or missing
            if method == "get":
                limit = 1
        elif method == "exclude":
            clauses, missing = _django_kwargs(call)
            unresolved = unresolved or missing
            if clauses:
                where.append("NOT (" + " AND ".join(clauses) + ")")
        elif method == "order_by":
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    field = arg.value
                    if field == "?":
                        unresolved = True
                        continue
                    if field.startswith("-"):
                        order.append(f'"{field[1:]}" DESC')
                    else:
                        order.append(f'"{field}" ASC')
                elif not isinstance(arg, ast.Constant):
                    unresolved = True
        elif method in {"values", "values_list", "only"}:
            names: list[str] = []
            for arg in call.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    names.append(f'"{arg.value}"')
                else:
                    unresolved = True
            if names:
                columns = ", ".join(names)
        elif method == "distinct":
            if call.args:
                # DISTINCT ON fields changes semantics; do not approximate it.
                unresolved = True
            else:
                distinct = True
        elif method == "count":
            terminal = "count"
        elif method == "exists":
            terminal = "exists"
        elif method in {"first", "last"}:
            terminal = method
            limit = 1
        elif method in {"all", "select_related", "prefetch_related", "annotate", "reverse", "defer"}:
            if method == "annotate" and (call.args or call.keywords):
                # Annotations can affect filters/ordering, which we do not
                # translate; leave the basic query form only when simpler.
                unresolved = True
            continue
        else:
            unresolved = True

    if unresolved:
        return None

    if terminal == "count":
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""
        sql = f"SELECT COUNT(*) FROM {table}{where_sql}"
        base_sql = sql
    elif terminal == "exists":
        sql = f"SELECT 1 FROM {table}"
        if where:
            sql += f" WHERE {' AND '.join(where)}"
        sql += " LIMIT 1"
        base_sql = sql
    else:
        if terminal == "first" and not order:
            order.append('"id" ASC')
        if terminal == "last":
            order = ['"id" DESC']
        sql = _assemble_select(
            columns=columns or "*",
            table=table,
            distinct=distinct,
            joins=[],
            where=where,
            group=[],
            having=[],
            order=order,
            limit=limit,
            offset=offset,
        )
        base_sql = sql
    description = f"{model}.objects.{'.'.join(methods_used)}(...)"
    return {
        "sql": sql,
        "base_sql": base_sql,
        "orm": "django",
        "model": model,
        "table": table,
        "description": description,
        "terminal": terminal,
    }


def _assemble_select(
    *,
    columns: str,
    table: str,
    distinct: bool,
    joins: list[str],
    where: list[str],
    group: list[str],
    having: list[str],
    order: list[str],
    limit: Optional[int],
    offset: Optional[int],
) -> str:
    sql = f"SELECT {'DISTINCT ' if distinct else ''}{columns} FROM {table}"
    if joins:
        sql += " " + " ".join(joins)
    if where:
        sql += " WHERE " + " AND ".join(where)
    if group:
        sql += " GROUP BY " + ", ".join(group)
    if having:
        sql += " HAVING " + " AND ".join(having)
    if order:
        sql += " ORDER BY " + ", ".join(order)
    if offset is not None and offset > 0:
        sql += f" OFFSET {offset}"
    if limit is not None:
        sql += f" LIMIT {limit}"
    return sql


# ---------------------------------------------------------------------------
# C# / Entity Framework Core extraction
# ---------------------------------------------------------------------------

_CSHARP_EF_HINT_RE = re.compile(
    r"Microsoft\.EntityFrameworkCore|DbContext|DbSet\s*<|\.FromSqlRaw\s*\(|\.FromSqlInterpolated\s*\("
    r"|\.ExecuteSqlRaw|\.ExecuteSqlInterpolated|AsNoTracking|ToListAsync|\[Table\(|\[Key\]",
    re.IGNORECASE,
)
_CSHARP_RAW_METHODS = (
    "FromSqlRaw",
    "FromSqlInterpolated",
    "ExecuteSqlRawAsync",
    "ExecuteSqlRaw",
    "ExecuteSqlInterpolatedAsync",
    "ExecuteSqlInterpolated",
    "SqlQueryRaw",
    "ExecuteSqlCommandAsync",
    "ExecuteSqlCommand",
)
_CSHARP_RAW_RE = re.compile(
    r"\b(" + "|".join(_CSHARP_RAW_METHODS) + r")\s*\(",
)
_CSHARP_CHAIN_METHODS = (
    "Where",
    "OrderBy",
    "OrderByDescending",
    "ThenBy",
    "ThenByDescending",
    "Take",
    "Skip",
    "Select",
    "Include",
    "First",
    "FirstAsync",
    "FirstOrDefault",
    "FirstOrDefaultAsync",
    "Single",
    "SingleAsync",
    "SingleOrDefault",
    "SingleOrDefaultAsync",
    "Last",
    "LastAsync",
    "LastOrDefault",
    "LastOrDefaultAsync",
    "Count",
    "CountAsync",
    "LongCount",
    "LongCountAsync",
    "Any",
    "AnyAsync",
    "ToList",
    "ToListAsync",
    "AsNoTracking",
    "AsEnumerable",
    "Distinct",
    "Find",
    "FindAsync",
    "FromSqlRaw",
    "FromSqlInterpolated",
)
_CSHARP_CHAIN_START_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*(?:"
    + "|".join(_CSHARP_CHAIN_METHODS)
    + r")\s*\("
)
_CSHARP_EF_ONLY_METHODS = {
    "AsNoTracking",
    "AsNoTrackingWithIdentityResolution",
    "ToListAsync",
    "FirstOrDefaultAsync",
    "SingleOrDefaultAsync",
    "FindAsync",
    "FromSqlRaw",
    "FromSqlInterpolated",
    "ExecuteDelete",
    "ExecuteUpdate",
}
_CSHARP_DB_BASE_RE = re.compile(r"(?:db|ctx|context|repo|repository|store|database)", re.IGNORECASE)
_CSHARP_LINQ_METHODS = {
    "where",
    "orderby",
    "orderbydescending",
    "thenby",
    "thenbydescending",
    "take",
    "skip",
    "select",
    "include",
    "distinct",
    "first",
    "firstordefault",
    "firstordefaultasync",
    "single",
    "singleordefault",
    "singleordefaultasync",
    "last",
    "lastordefault",
    "count",
    "countasync",
    "longcount",
    "longcountasync",
    "any",
    "anyasync",
    "tolist",
    "tolistasync",
    "asnotracking",
    "asenumerable",
    "find",
    "findasync",
    "fromsqlraw",
    "fromsqlinterpolated",
}


def _csharp_strip_async(name: str) -> str:
    if name.endswith("Async") and len(name) > 5:
        return name[:-5]
    return name


def _csharp_skip_ws(source: str, pos: int) -> int:
    while pos < len(source) and source[pos].isspace():
        pos += 1
    return pos


def _csharp_read_string(source: str, pos: int) -> tuple[Optional[str], bool, int]:
    """Read a C# string literal starting at ``pos``.

    Returns ``(content, interpolated, end_pos)``. ``content`` is the raw text
    between the quotes (escapes processed, interpolations preserved as
    ``{expr}`` for the caller). Returns ``(None, False, pos)`` if not a string.
    """
    interpolated = False
    verbatim = False
    i = pos
    while i < len(source) and source[i] in "$@":
        if source[i] == "$":
            interpolated = True
        else:
            verbatim = True
        i += 1
    if i >= len(source) or source[i] != '"':
        return None, False, pos
    # Raw string literals (C# 11): """ ... """
    if source.startswith('"""', i):
        end = source.find('"""', i + 3)
        if end == -1:
            return None, False, pos
        return source[i + 3 : end], interpolated, end + 3
    i += 1
    chars: list[str] = []
    while i < len(source):
        ch = source[i]
        if verbatim and ch == '"':
            if i + 1 < len(source) and source[i + 1] == '"':
                chars.append('"')
                i += 2
                continue
            return "".join(chars), interpolated, i + 1
        if not verbatim and ch == "\\":
            if i + 1 < len(source):
                nxt = source[i + 1]
                chars.append({"n": "\n", "t": "\t", "r": "\r", "0": "\0"}.get(nxt, nxt))
                i += 2
                continue
        if ch == '"':
            return "".join(chars), interpolated, i + 1
        chars.append(ch)
        i += 1
    return None, False, pos


def _split_top_level_commas(text: str) -> list[str]:
    """Split arguments while preserving literals and nested groups."""
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"' or (ch in "@$" and _string_prefix_at(text, i)):
            # Consume full string literal.
            j = i
            while j < n and text[j] in "$@":
                j += 1
            verbatim = "@" in text[i:j]
            j += 1  # opening quote
            while j < n:
                if not verbatim and text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    if verbatim and j + 1 < n and text[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            current.append(text[i:j])
            i = j
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "'":
                    j += 1
                    break
                j += 1
            current.append(text[i:j])
            i = j
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    if current or parts:
        parts.append("".join(current).strip())
    return [p for p in parts if p]


def _string_prefix_at(source: str, pos: int) -> bool:
    i = pos
    while i < len(source) and source[i] in "$@":
        i += 1
    return i > pos and i < len(source) and source[i] == '"'


def _csharp_call_at(source: str, open_paren: int) -> tuple[str, int]:
    """Return (args_text, end_index_after_close_paren) for a call at ``(``."""
    depth = 0
    i = open_paren
    chars: list[str] = []
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == '"' or (ch in "@$" and _string_prefix_at(source, i)):
            j = i
            while j < n and source[j] in "$@":
                j += 1
            verbatim = "@" in source[i:j]
            j += 1
            while j < n:
                if not verbatim and source[j] == "\\":
                    j += 2
                    continue
                if source[j] == '"':
                    if verbatim and j + 1 < n and source[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            chars.append(source[i:j])
            i = j
            continue
        if ch == "'":
            j = i + 1
            while j < n:
                if source[j] == "\\":
                    j += 2
                    continue
                if source[j] == "'":
                    j += 1
                    break
                j += 1
            chars.append(source[i:j])
            i = j
            continue
        if ch == "(":
            depth += 1
            if depth == 1:
                i += 1
                continue
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return "".join(chars), i + 1
        chars.append(ch)
        i += 1
    return None, open_paren  # type: ignore[return-value]


def _csharp_unescape_interpolated(content: str) -> str:
    """Turn a C# interpolated string body into SQL with ``@pN`` placeholders."""
    out: list[str] = []
    i = 0
    param = 0
    n = len(content)
    while i < n:
        ch = content[i]
        if ch == "{":
            if i + 1 < n and content[i + 1] == "{":
                out.append("{")
                i += 2
                continue
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if content[j] == "{":
                    depth += 1
                elif content[j] == "}":
                    depth -= 1
                j += 1
            out.append(f"@p{param}")
            param += 1
            i = j
            continue
        if ch == "}" and i + 1 < n and content[i + 1] == "}":
            out.append("}")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _csharp_string_sql(arg: str) -> Optional[str]:
    """Extract SQL from a C# string / interpolated string argument expression."""
    arg = arg.strip()
    # Handle string concatenation of literals: "SELECT ..." + " WHERE ..."
    if "+" in arg and not (arg.startswith("$") or arg.startswith("@") or arg.startswith('"')):
        return None
    content, interpolated, end = _csharp_read_string(arg, 0)
    if content is None or end != len(arg):
        return None
    if interpolated:
        return _csharp_unescape_interpolated(content)
    return content


def _csharp_line(source: str, pos: int) -> int:
    return source.count("\n", 0, pos) + 1


def _csharp_context(source: str, pos: int) -> tuple[Optional[str], Optional[str]]:
    prefix = source[max(0, pos - 6000) : pos]
    class_name: Optional[str] = None
    class_matches = list(re.finditer(r"\b(?:class|record|struct)\s+([A-Za-z_][A-Za-z0-9_]*)", prefix))
    if class_matches:
        class_name = class_matches[-1].group(1)
    func: Optional[str] = None
    skip = {"if", "for", "foreach", "while", "switch", "catch", "using", "lock", "return", "nameof", "typeof"}
    method_re = re.compile(
        r"(?:^|[;{}\n])\s*(?:(?:public|private|protected|internal|static|async|virtual|override|sealed|partial|new|extern|unsafe)\s+)*"
        r"(?:Task\s*<[^>]+>|IActionResult|ActionResult|void|bool|int|long|string|object|[A-Za-z_][\w<>\[\]?.,]*)\s+"
        r"([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*(?:\{|=>|where\b)",
        re.MULTILINE,
    )
    for match in method_re.finditer(prefix):
        name = match.group(1)
        if name in skip:
            continue
        if match.end() >= len(prefix) - 2 or prefix[match.end() :].strip() == "":
            func = name
    if func is None:
        # Arrow-bodied or accessor inside a method; fall back to last match.
        matches = [m.group(1) for m in method_re.finditer(prefix) if m.group(1) not in skip]
        if matches:
            func = matches[-1]
    return class_name, func


def _parse_csharp_string_literal(token: str) -> Optional[str]:
    token = token.strip()
    if not token:
        return None
    content, _, end = _csharp_read_string(token, 0)
    if content is None or end != len(token):
        return None
    return content


def _csharp_expr_to_sql(expr: str, param: str) -> Optional[str]:
    """Best-effort translation of a C# lambda predicate to SQL."""
    text = expr.strip()
    if not text:
        return None
    # Interpolated strings are dynamic expressions, not static predicates.
    if re.search(r'\$"|\$@"|@\$"', text):
        return None
    strings: list[str] = []

    def protect(match: re.Match[str]) -> str:
        raw = _parse_csharp_string_literal(match.group(0))
        if raw is None:
            raw = match.group(0)
        strings.append("'" + raw.replace("'", "''") + "'")
        return f"__STR{len(strings) - 1}__"

    # Protect standard string literals (not interpolated; those are too dynamic).
    protected = re.sub(r'"(?:\\.|[^"\\])*"', protect, text)

    # EF.Property<T>(param, "Name") -> "Name"
    protected = re.sub(
        r'EF\.Property\s*<[^>]+>\s*\(\s*[A-Za-z_]\w*\s*,\s*"([A-Za-z_]\w*)"\s*\)',
        r'"\1"',
        protected,
    )

    # x.Prop.Contains("abc") etc. — string literals are already SQL-quoted
    # placeholders here, so operate on the protected text.
    def string_method(match: re.Match[str]) -> str:
        member = match.group(1)
        method = match.group(2)
        placeholder = match.group(3)
        raw = strings[int(placeholder)]
        value = raw[1:-1].replace("''", "'")
        if method in {"Contains", "StartsWith", "EndsWith"}:
            pattern = {"Contains": f"%{value}%", "StartsWith": f"{value}%", "EndsWith": f"%{value}"}[method]
            return f'"{member}" LIKE \'' + pattern.replace("'", "''") + "'"
        if method == "Equals":
            return f'"{member}" = {raw}'
        return match.group(0)

    protected = re.sub(
        r'\b'
        + re.escape(param)
        + r'\.([A-Za-z_]\w*)\.(Contains|StartsWith|EndsWith|Equals)\s*\(\s*__STR(\d+)__\s*\)',
        string_method,
        protected,
    )
    # Any remaining member method call on the lambda parameter (e.g.
    # ``o.Name.Contains(term)`` with a non-literal argument, or ``o.Name.ToLower()``)
    # cannot be translated faithfully.
    if re.search(
        r"\b" + re.escape(param) + r"\.[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\s*\(",
        protected,
    ):
        return None

    # Member access chains: allow param.Prop and nullable param.Prop.Value,
    # but refuse navigation chains (param.Navigation.Property): their JOIN is
    # implicit in EF Core and cannot be reconstructed from the expression alone.
    member_chain_error = False

    def member(match: re.Match[str]) -> str:
        nonlocal member_chain_error
        prop = match.group(1)
        full = match.group(0)
        parts = [part for part in full[len(param) :].split(".") if part]
        if len(parts) == 2 and parts[1] == "Value":
            return f'"{prop}"'
        if len(parts) != 1:
            member_chain_error = True
            return full
        return f'"{prop}"'

    protected = re.sub(
        r'\b' + re.escape(param) + r'\.([A-Za-z_]\w*)(?:\.[A-Za-z_]\w*)*',
        member,
        protected,
    )
    if member_chain_error:
        return None

    # Boolean / null / null-comparison operators.
    protected = protected.replace("&&", " AND ").replace("||", " OR ")
    protected = re.sub(r"==\s*null\b", "IS NULL", protected)
    protected = re.sub(r"!=\s*null\b", "IS NOT NULL", protected)
    protected = re.sub(r"==\s*true\b", "IS TRUE", protected)
    protected = re.sub(r"==\s*false\b", "IS FALSE", protected)
    protected = protected.replace("==", "=").replace("!=", "<>")
    protected = re.sub(r"\btrue\b", "TRUE", protected)
    protected = re.sub(r"\bfalse\b", "FALSE", protected)
    protected = re.sub(r"\bnull\b", "NULL", protected)
    # Negation: !x -> NOT x
    protected = re.sub(r"!(?![=])", "NOT ", protected)
    # Enum values: Some.Enum.Value -> 'Value' (skip DateTime.UtcNow handled first)
    protected = re.sub(r"\bDateTime\.UtcNow\b", "NOW()", protected)
    protected = re.sub(r"\bDateTime\.Now\b", "NOW()", protected)
    protected = re.sub(r"\b([A-Z][A-Za-z0-9_]*)\.([A-Z][A-Za-z0-9_]*)\b", r"'\2'", protected)
    # Decimal suffix 10m / 10.5M
    protected = re.sub(r"\b(\d+(?:\.\d+)?)[mMdDfF]\b", r"\1", protected)
    # Remove .ToString() / .Value
    protected = re.sub(r"\.ToString\(\)", "", protected)
    protected = re.sub(r"\.Value\b", "", protected)
    # Reject expressions we could not translate: a leftover lambda parameter,
    # method calls on members, or remaining function calls (other than NOW(),
    # which we emit ourselves). Emitting them as SQL would produce a misleading
    # query fingerprint.
    if re.search(rf"\b{re.escape(param)}\b", protected):
        return None
    if re.search(r"\.\s*[A-Za-z_]\w*\s*\(", protected):
        return None
    if re.search(r"\b(?!NOW\b)[A-Za-z_]\w*\s*\(", protected):
        return None
    if re.search(r'"\s*\(', protected):
        return None
    # Parenthesised expressions with IS NULL need wrapping; leave as is.
    for idx, literal in enumerate(strings):
        protected = protected.replace(f"__STR{idx}__", literal)
    protected = re.sub(r"\s+", " ", protected).strip()
    if not protected or "__STR" in protected:
        return None
    # Reject if it still looks like C# code rather than SQL conditions.
    if any(token in protected for token in ("=>", "?.", "??", "var ", "new {")):
        return None
    return protected


def _csharp_lambda_body(args: list[str], *, want_lambda: bool = True) -> tuple[Optional[str], Optional[str]]:
    """Return (parameter_name, body_expression) from the last lambda argument."""
    for arg in reversed(args):
        if "=>" not in arg:
            continue
        head, body = arg.split("=>", 1)
        head = head.strip()
        # Lambda parameter: x, (x), (o, i), or typed: Order o
        head = head.strip("()")
        params = [p.strip().split()[-1] for p in head.split(",") if p.strip()]
        if params:
            return params[0], body.strip()
    if want_lambda:
        return None, None
    return None, args[-1].strip() if args else None


def _csharp_chain_sql(
    base: str, dbset: str, chain: list[tuple[str, list[str]]]
) -> Optional[dict[str, Any]]:
    table = dbset
    columns = "*"
    where: list[str] = []
    order: list[str] = []
    limit: Optional[int] = None
    offset: Optional[int] = None
    distinct = False
    terminal: Optional[str] = None
    emitted_methods: list[str] = []

    def predicate_sql(args: list[str]) -> tuple[bool, Optional[str]]:
        """Return (has_lambda, translated_sql) for an optional predicate lambda."""
        param, body = _csharp_lambda_body(args)
        if not body or not param:
            return False, None
        return True, _csharp_expr_to_sql(body, param)

    for raw_method, args in chain:
        method = _csharp_strip_async(raw_method)
        if method in {"FromSqlRaw", "FromSqlInterpolated"}:
            return None
        emitted_methods.append(raw_method)
        if method == "Where":
            _, sql = predicate_sql(args)
            if args and not sql:
                # Never emit a query that silently drops a predicate.
                return None
            if sql:
                # Handle top-level OR: SQL precedence differs with AND appends.
                if " OR " in sql:
                    sql = f"({sql})"
                where.append(sql)
        elif method in {"OrderBy", "OrderByDescending", "ThenBy", "ThenByDescending"}:
            if args:
                param, body = _csharp_lambda_body(args)
                prop: Optional[str] = None
                if body:
                    body_clean = body.strip()
                    if param and param in body_clean:
                        prop = re.sub(rf"^{re.escape(param)}\.([A-Za-z_]\w*).*$", r"\1", body_clean)
                    else:
                        prop = body_clean
                if not prop or not re.fullmatch(r"[A-Za-z_]\w*", prop):
                    return None
                desc = method.endswith("Descending")
                order.append(f'"{prop}" {"DESC" if desc else "ASC"}')
        elif method == "Select":
            if args:
                param, body = _csharp_lambda_body(args)
                resolved_columns: Optional[str] = None
                if body and param:
                    body = body.strip()
                    if body.startswith("new"):
                        # Anonymous projection: take simple member accesses only.
                        props = re.findall(rf"\b{re.escape(param)}\.([A-Za-z_]\w*)", body)
                        if props:
                            resolved_columns = ", ".join(f'"{p}"' for p in dict.fromkeys(props))
                    else:
                        match = re.fullmatch(rf"{re.escape(param)}\.([A-Za-z_]\w*)", body)
                        if match:
                            resolved_columns = f'"{match.group(1)}"'
                if not resolved_columns:
                    return None
                columns = resolved_columns
        elif method == "Take":
            if args:
                if not re.fullmatch(r"\d+", args[0].strip()):
                    return None
                limit = int(args[0].strip())
        elif method == "Skip":
            if args:
                if not re.fullmatch(r"\d+", args[0].strip()):
                    return None
                offset = int(args[0].strip())
        elif method == "Distinct":
            distinct = True
        elif method in {"Count", "LongCount"}:
            _, sql = predicate_sql(args)
            if args and not sql:
                return None
            if sql:
                if " OR " in sql:
                    sql = f"({sql})"
                where.append(sql)
            terminal = "count"
        elif method == "Any":
            _, sql = predicate_sql(args)
            if args and not sql:
                return None
            if sql:
                if " OR " in sql:
                    sql = f"({sql})"
                where.append(sql)
            terminal = "any"
        elif method in {"First", "FirstOrDefault", "Single", "SingleOrDefault", "Last", "LastOrDefault"}:
            _, sql = predicate_sql(args)
            if args and not sql:
                return None
            if sql:
                if " OR " in sql:
                    sql = f"({sql})"
                where.append(sql)
            terminal = "first" if not method.startswith("Last") else "last"
        elif method in {"Find", "FindAsync"}:
            if args:
                literal = args[0].strip()
                if re.fullmatch(r"-?\d+(\.\d+)?", literal):
                    where.append(f'"Id" = {literal}')
                elif literal.startswith('"') and _parse_csharp_string_literal(literal) is not None:
                    where.append(f'"Id" = {literal}')
                else:
                    return None
                limit = 1
        elif method in {"Include", "ToList", "AsNoTracking", "AsEnumerable", "AsNoTrackingWithIdentityResolution"}:
            continue

    if terminal == "last":
        order = ['"Id" DESC']
        limit = 1
    elif terminal == "first":
        limit = 1

    if terminal == "count":
        where_sql = f" WHERE {' AND '.join(where)}" if where else ""
        sql = f'SELECT COUNT(*) FROM "{table}"{where_sql}'
    elif terminal == "any":
        sql = f'SELECT 1 FROM "{table}"'
        if where:
            sql += f" WHERE {' AND '.join(where)}"
        sql += " LIMIT 1"
    else:
        sql = f'SELECT {"DISTINCT " if distinct else ""}{columns} FROM "{table}"'
        if where:
            sql += " WHERE " + " AND ".join(where)
        if order:
            sql += " ORDER BY " + ", ".join(order)
        if offset is not None and offset > 0:
            sql += f" OFFSET {offset}"
        if limit is not None:
            sql += f" LIMIT {limit}"
    description = f"{base}.{dbset}." + ".".join(f"{m}(...)" for m in emitted_methods)
    return {
        "sql": sql,
        "orm": "efcore",
        "model": dbset,
        "table": dbset,
        "description": description,
    }


def extract_queries_from_csharp(source: str, source_file: str = "<string>") -> list[ExtractedQuery]:
    """Extract SQL and reconstructed EF Core LINQ queries from C# source."""
    if not _CSHARP_EF_HINT_RE.search(source):
        return []
    results: list[ExtractedQuery] = []
    seen: set[tuple[int, str]] = set()
    raw_spans: list[tuple[int, int]] = []

    def add(
        pos: int,
        *,
        sql: Optional[str],
        kind: str,
        description: str,
        orm: str = "efcore",
        model: Optional[str] = None,
        table: Optional[str] = None,
    ) -> None:
        if not sql:
            return
        line = _csharp_line(source, pos)
        key = (line, sql)
        if key in seen:
            return
        seen.add(key)
        cls, func = _csharp_context(source, pos)
        results.append(
            ExtractedQuery(
                id=f"{source_file}:{line}",
                sql=sql,
                description=description,
                source_file=source_file,
                source_line=line,
                language="csharp",
                kind=kind,
                orm=orm,
                fingerprint=fingerprint_sql(sql),
                comment_qid=extract_comment_qid(sql),
                model=model,
                table=table,
                function=func,
                class_name=cls,
            )
        )

    # --- raw SQL / interpolated SQL --------------------------------------
    for match in _CSHARP_RAW_RE.finditer(source):
        method = match.group(1)
        open_paren = source.find("(", match.start(1) + len(method))
        args_text, end = _csharp_call_at(source, open_paren)
        if args_text is None:
            continue
        raw_spans.append((open_paren, end))
        args = _split_top_level_commas(args_text)
        if not args:
            continue
        sql = _csharp_string_sql(args[0])
        if sql and _looks_like_sql(sql, require_structure=False):
            add(
                match.start(),
                sql=sql,
                kind="raw_sql",
                description=f"{method}(...)",
                model=None,
                table=None,
            )

    # --- LINQ chains ------------------------------------------------------
    consumed_until = -1
    for match in _CSHARP_CHAIN_START_RE.finditer(source):
        if match.start() < consumed_until:
            continue
        if any(start <= match.start() < end for start, end in raw_spans):
            continue
        base = match.group(1)
        dbset = match.group(2)
        chain: list[tuple[str, list[str]]] = []
        # Parse the full chain from the first method onward.
        method_re = re.compile(r"\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(")
        # Position the regex right after base.dbset.
        pos = method_re.match(source, match.end(2))
        if pos is None:
            continue
        chain_end = match.end()
        while pos is not None:
            method_name = pos.group(1)
            paren = source.find("(", pos.end() - 1)
            args_text, end = _csharp_call_at(source, paren)
            if args_text is None:
                break
            args = _split_top_level_commas(args_text)
            chain.append((method_name, args))
            chain_end = end
            pos = method_re.match(source, end)
        if not chain:
            continue
        consumed_until = chain_end
        normalized = [_csharp_strip_async(m) for m, _ in chain]
        if normalized and normalized[0] in {"FromSqlRaw", "FromSqlInterpolated"}:
            continue
        ef_evidence = any(m in _CSHARP_EF_ONLY_METHODS for m, _ in chain) or any(
            m.lower() in {"tolistasync", "firstordefaultasync", "singleordefaultasync"} for m, _ in chain
        )
        base_ok = bool(_CSHARP_DB_BASE_RE.search(base)) or ef_evidence
        if not base_ok:
            continue
        if not any(m in _CSHARP_LINQ_METHODS or _csharp_strip_async(m).lower() in _CSHARP_LINQ_METHODS for m, _ in chain):
            continue
        built = _csharp_chain_sql(base, dbset, chain)
        if built is None:
            continue
        add(
            match.start(),
            sql=built["sql"],
            kind="orm_builder",
            description=built["description"],
            orm=built["orm"],
            model=built["model"],
            table=built["table"],
        )
    results.sort(key=lambda item: (item.source_line, item.id))
    return results


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _call_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _first_string_arg(node: ast.Call) -> Optional[str]:
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.JoinedStr):
            return None
    for keyword in node.keywords:
        if keyword.arg in {"sql", "statement", "query"} and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
            return keyword.value.value
    return None


def _looks_like_sql(text: str, *, require_structure: bool = True) -> bool:
    if not text or len(text.strip()) < 8:
        return False
    if not _SQL_START_RE.match(text):
        return False
    if not require_structure:
        return True
    # Guard against prose that merely starts with a SQL verb ("Select a plan")
    # when scanning arbitrary helper calls: require SQL-ish structure, either
    # upper-case SQL keywords or SQL punctuation/literals.
    keywords = _SQL_KEYWORD_RE.findall(text)
    if len(keywords) < 2:
        return False
    first_word = text.lstrip().split(None, 1)[0]
    if first_word.isupper() and all(word.isupper() for word in keywords):
        return True
    return bool(_SQL_STRUCTURE_RE.search(text))


def _django_model(func: ast.AST) -> Optional[str]:
    # Model.objects.raw -> Attribute(value=Attribute(value=Name(Model), attr=objects), attr=raw)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        inner = func.value.value
        if isinstance(inner, ast.Name):
            return inner.id
    return None


def _first_model_arg(node: ast.Call) -> Optional[str]:
    for arg in node.args:
        if isinstance(arg, ast.Name):
            return arg.id
        if isinstance(arg, ast.Attribute):
            return arg.attr
    return None


def _camel_to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _table_for_model(model: str) -> str:
    """Heuristic default relational table name for an ORM model class."""
    snake = _camel_to_snake(model)
    if not snake:
        return snake
    if snake.endswith(("s", "x", "z", "ch", "sh")):
        return snake + "es"
    if snake.endswith("y") and len(snake) > 1 and snake[-2] not in "aeiou":
        return snake[:-1] + "ies"
    return snake + "s"


def extract_queries_from_source(
    source: str, source_file: str = "<string>", language: str = "python"
) -> list[ExtractedQuery]:
    """Extract SQL queries from Python (default) or C# source code."""
    lang = language.lower()
    if lang in {"csharp", "c#", "cs", "dotnet"}:
        return extract_queries_from_csharp(source, source_file)
    try:
        tree = ast.parse(source, filename=source_file)
    except SyntaxError:
        return []
    extractor = _PythonExtractor(source_file, source.splitlines())
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    extractor.parents = parents
    extractor.visit(tree)
    return extractor.results


def _language_for_path(path: Path) -> Optional[str]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return "python"
    if suffix == ".cs":
        return "csharp"
    return None


def extract_queries_from_file(path: str | Path) -> list[ExtractedQuery]:
    path = Path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    language = _language_for_path(path) or "python"
    return extract_queries_from_source(source, source_file=str(path), language=language)


def _normalize_languages(languages: Optional[list[str]]) -> set[str]:
    if not languages:
        return {"python"}
    normalized: set[str] = set()
    for lang in languages:
        low = str(lang).lower()
        if low in {"python", "py"}:
            normalized.add("python")
        elif low in {"csharp", "c#", "cs", "dotnet", "efcore"}:
            normalized.add("csharp")
    return normalized


def extract_queries_from_tree(
    roots: Iterable[str | Path],
    *,
    languages: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
) -> list[ExtractedQuery]:
    """Walk source roots and extract queries from supported files."""
    langs = _normalize_languages(languages)
    excluded = set(
        exclude or [".venv", "venv", "node_modules", ".git", "build", "dist", ".traceimpact", ".planguard"]
    )
    results: list[ExtractedQuery] = []
    seen_files: set[Path] = set()
    for root in roots:
        root_path = Path(root).resolve()
        candidates: list[Path]
        if root_path.is_file():
            candidates = [root_path]
        elif root_path.is_dir():
            candidates = []
            if "python" in langs:
                candidates.extend(sorted(root_path.rglob("*.py")))
            if "csharp" in langs:
                candidates.extend(sorted(root_path.rglob("*.cs")))
        else:
            continue
        for file in candidates:
            if any(part in excluded for part in file.parts):
                continue
            if file in seen_files:
                continue
            seen_files.add(file)
            language = _language_for_path(file)
            if language is None or language not in langs:
                continue
            results.extend(extract_queries_from_file(file))
    return results
