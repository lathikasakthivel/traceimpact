"""Versioned schema catalog built from migration SQL.

The catalog is a lightweight in-memory model of tables, columns, indexes and
constraints reconstructed from migration files in order. Comparing two catalog
snapshots (for example the target branch and the PR head) produces precise
schema deltas, including *which table and columns a dropped index belonged to*,
which is information a single ``DROP INDEX`` statement does not contain.

This module deliberately reuses :func:`traceimpact.sql.dependencies.parse_schema_changes`
and the existing statement splitter rather than re-implementing SQL parsing.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from traceimpact.impact.dynamic import analyze_dynamic_sql
from traceimpact.sql.dependencies import SchemaChange, parse_schema_changes
from traceimpact.sql.parser import quiet_sqlglot, split_sql_statements


@dataclass
class ParsedChange:
    """A :class:`SchemaChange` located in a migration file."""

    change: SchemaChange
    file: str
    line: Optional[int] = None
    dynamic: bool = False
    conditional: Optional[str] = None
    source_statement: str = ""
    notes: list[str] = field(default_factory=list)


def _replace_identifier(sql: str, old: str, new: str) -> str:
    """Rename an identifier in a SQL fragment, skipping string literals."""
    if not sql or not old:
        return sql
    pattern = re.compile(rf"(?<![A-Za-z0-9_$]){re.escape(old)}(?![A-Za-z0-9_$])", re.IGNORECASE)
    parts = re.split(r"('(?:[^']|'')*')", sql)
    for index in range(0, len(parts), 2):
        parts[index] = pattern.sub(new, parts[index])
    return "".join(parts)


@dataclass
class IndexDef:
    """A modeled PostgreSQL index, including advanced/key-term metadata."""

    name: str
    table: str
    columns: list[str] = field(default_factory=list)
    unique: bool = False
    using: str = "btree"
    where: Optional[str] = None
    raw: str = ""
    include: list[str] = field(default_factory=list)
    expressions: list[str] = field(default_factory=list)
    terms: list[dict[str, Any]] = field(default_factory=list)
    concurrently: bool = False
    storage_parameters: dict[str, str] = field(default_factory=dict)

    def create_sql(self) -> str:
        """Return executable SQL that (re)creates this index."""
        raw = (self.raw or "").strip()
        if raw and "create" in raw.lower():
            return raw if raw.endswith(";") else raw + ";"
        unique = "UNIQUE " if self.unique else ""
        if self.terms:
            key_parts = []
            for term in self.terms:
                part = str(term.get("expression") or term.get("column") or "")
                if term.get("desc"):
                    part += " DESC"
                if term.get("opclass"):
                    part += f" {term['opclass']}"
                key_parts.append(part)
            columns = ", ".join(key_parts) if key_parts else "id"
        elif self.columns:
            columns = ", ".join(self.columns)
        elif self.expressions:
            columns = ", ".join(self.expressions)
        else:
            columns = "id"
        using = f" USING {self.using}" if self.using and self.using != "btree" else ""
        include = f" INCLUDE ({', '.join(self.include)})" if self.include else ""
        where = f" WHERE {self.where}" if self.where else ""
        return f"CREATE {unique}INDEX IF NOT EXISTS {self.name} ON {self.table}{using} ({columns}){include}{where};"


@dataclass
class TableDef:
    """A modeled table (or partitioned-table root/partition)."""

    name: str
    columns: dict[str, str] = field(default_factory=dict)
    constraints: set[str] = field(default_factory=set)
    indexes: set[str] = field(default_factory=set)
    column_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    constraint_details: list[dict[str, Any]] = field(default_factory=list)
    partition_by: Optional[str] = None
    partition_of: Optional[str] = None
    partition_bound: Optional[str] = None
    inherits: list[str] = field(default_factory=list)


@dataclass
class ViewDef:
    name: str
    definition: str = ""
    materialized: bool = False
    depends_on: list[str] = field(default_factory=list)
    raw: str = ""


@dataclass
class SequenceDef:
    name: str
    start: Optional[str] = None
    increment: Optional[str] = None
    minvalue: Optional[str] = None
    maxvalue: Optional[str] = None
    cycle: bool = False
    raw: str = ""


@dataclass
class TypeDef:
    name: str
    kind: str = "other"
    values: list[str] = field(default_factory=list)
    definition: str = ""
    raw: str = ""


@dataclass
class CatalogDelta:
    """One difference between two schema catalog snapshots."""

    operation: str
    table: Optional[str] = None
    columns: list[str] = field(default_factory=list)
    index: Optional[str] = None
    constraints: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    previous_sql: Optional[str] = None


class SchemaCatalog:
    """Tables, columns, indexes, constraints and objects reconstructed from migrations."""

    def __init__(self) -> None:
        self.tables: dict[str, TableDef] = {}
        self.indexes: dict[str, IndexDef] = {}
        self.views: dict[str, ViewDef] = {}
        self.materialized_views: dict[str, ViewDef] = {}
        self.sequences: dict[str, SequenceDef] = {}
        self.types: dict[str, TypeDef] = {}
        # Modeling uncertainty notes (dynamic SQL, CTAS, unparsed statements).
        self.notes: list[str] = []

    # -- construction ------------------------------------------------------
    def apply(self, change: SchemaChange) -> None:
        op = change.operation
        table = change.table.lower() if change.table else None
        details = change.details or {}
        if op == "create_table" and table:
            existing = self.tables.setdefault(table, TableDef(name=table))
            types = details.get("column_types") or {}
            column_details = details.get("column_details") or {}
            for col in change.columns:
                existing.columns[col] = str(types.get(col, existing.columns.get(col, "")))
                if col in column_details:
                    existing.column_details[col] = dict(column_details[col])
            existing.constraints |= {c for c in change.constraints if c}
            for cdetail in details.get("constraint_details") or []:
                if cdetail not in existing.constraint_details:
                    existing.constraint_details.append(dict(cdetail))
            if details.get("partition_by"):
                existing.partition_by = str(details["partition_by"])
            if details.get("partition_of"):
                existing.partition_of = str(details["partition_of"]).lower()
            if details.get("partition_bound"):
                existing.partition_bound = str(details["partition_bound"])
            if details.get("inherits"):
                existing.inherits = [str(item).lower() for item in details["inherits"]]
            as_select = details.get("as_select")
            if as_select and not change.columns:
                self.notes.append(
                    f"Table '{table}' is created with CREATE TABLE AS SELECT; columns are inferred from the query."
                )
        elif op == "alter_table" and table:
            target = self.tables.setdefault(table, TableDef(name=table))
            for col in details.get("added_columns") or []:
                target.columns[col] = str((details.get("added_column_types") or {}).get(col, ""))
            added_details = details.get("added_column_details") or {}
            for col, cdetail in added_details.items():
                target.column_details[col] = dict(cdetail)
            for col in details.get("dropped_columns") or []:
                target.columns.pop(col, None)
                target.column_details.pop(col, None)
                self._drop_column_from_indexes(table, col)
                target.constraint_details = [
                    c for c in target.constraint_details if col not in (c.get("columns") or [])
                ]
            for col, dtype in (details.get("type_changes") or {}).items():
                if col in target.columns or not target.columns:
                    target.columns[col] = str(dtype)
                    target.column_details.setdefault(col, {})["type"] = str(dtype)
            # Per-column ALTER COLUMN actions (nullability, defaults, generated).
            for col, actions in (details.get("column_changes") or {}).items():
                cdetail = target.column_details.setdefault(col, {})
                for action in actions:
                    kind = action.get("action")
                    if kind == "set_not_null":
                        cdetail["not_null"] = True
                        target.constraints.add("not_null")
                    elif kind == "drop_not_null":
                        cdetail["not_null"] = False
                        if not any(
                            bool((info or {}).get("not_null")) for info in target.column_details.values()
                        ):
                            target.constraints.discard("not_null")
                    elif kind == "set_default":
                        cdetail["default"] = action.get("default")
                    elif kind == "drop_default":
                        cdetail["default"] = None
                    elif kind == "add_generated":
                        cdetail["generated"] = action.get("expression")
                    elif kind == "type_changed":
                        cdetail["type"] = action.get("to")
            # Generic alter_table changes without structured details: add/keep columns.
            for col in change.columns:
                if col not in (details.get("dropped_columns") or []):
                    target.columns.setdefault(col, "")
            for cdetail in details.get("constraint_details") or []:
                if cdetail not in target.constraint_details:
                    target.constraint_details.append(dict(cdetail))
        elif op == "add_constraint" and table:
            target = self.tables.setdefault(table, TableDef(name=table))
            target.constraints |= {c for c in change.constraints if c}
            if details and details.get("kind"):
                entry = {k: v for k, v in details.items() if k != "added_constraints"}
                if entry not in target.constraint_details:
                    target.constraint_details.append(entry)
        elif op == "drop_constraint" and table:
            target = self.tables.get(table)
            if target is not None:
                labels = {c for c in change.constraints if c}
                target.constraints -= labels
                target.constraint_details = [
                    c
                    for c in target.constraint_details
                    if (c.get("name") not in labels and c.get("kind") not in labels)
                ]
        elif op == "rename_constraint" and table:
            target = self.tables.get(table)
            old = str(details.get("from") or next(iter(change.constraints), "")).lower()
            new = str(details.get("to") or "").lower()
            if target is not None and old and new:
                target.constraints.discard(old)
                target.constraints.add(new)
                for cdetail in target.constraint_details:
                    if cdetail.get("name") == old:
                        cdetail["name"] = new
        elif op == "create_index":
            name = change.index.lower() if change.index else None
            if not name:
                return
            columns = list(details.get("index_columns_ordered") or sorted(change.columns))
            raw = change.raw.strip()
            if raw and not raw.rstrip().endswith(";"):
                raw += ";"
            index_def = IndexDef(
                name=name,
                table=table or "",
                columns=[c.lower() for c in columns],
                unique=bool(details.get("unique")),
                using=str(details.get("using") or "btree").lower(),
                where=details.get("where"),
                raw=raw,
                include=[str(c).lower() for c in (details.get("include_columns") or [])],
                expressions=[str(e) for e in (details.get("index_expressions") or [])],
                terms=list(details.get("index_terms") or []),
                concurrently=bool(details.get("concurrently")),
                storage_parameters={
                    str(k): str(v) for k, v in (details.get("storage_parameters") or {}).items()
                },
            )
            self.indexes[name] = index_def
            if table:
                self.tables.setdefault(table, TableDef(name=table)).indexes.add(name)
        elif op == "drop_index":
            name = change.index.lower() if change.index else None
            if not name:
                return
            existing = self.indexes.pop(name, None)
            if existing is not None and existing.table in self.tables:
                self.tables[existing.table].indexes.discard(name)
            else:
                for table_def in self.tables.values():
                    table_def.indexes.discard(name)
        elif op == "rename_index":
            old = str(details.get("from") or change.index or "").lower()
            new = str(details.get("to") or "").lower()
            if old and new and old in self.indexes:
                index_def = self.indexes.pop(old)
                index_def.name = new
                index_def.raw = ""
                self.indexes[new] = index_def
                if index_def.table in self.tables:
                    table_def = self.tables[index_def.table]
                    table_def.indexes.discard(old)
                    table_def.indexes.add(new)
        elif op == "create_view" or op == "create_materialized_view":
            name = table
            if not name:
                return
            view = ViewDef(
                name=name,
                definition=str(details.get("definition") or ""),
                materialized=op == "create_materialized_view",
                depends_on=[str(t).lower() for t in (details.get("depends_on") or [])],
                raw=(change.raw or "").strip(),
            )
            store = self.materialized_views if view.materialized else self.views
            if details.get("replace") or name not in store:
                store[name] = view
        elif op == "drop_view":
            if table:
                self.views.pop(table, None)
        elif op == "drop_materialized_view":
            if table:
                self.materialized_views.pop(table, None)
        elif op == "create_sequence":
            if table:
                self.sequences[table] = SequenceDef(
                    name=table,
                    start=_opt_str(details.get("start")),
                    increment=_opt_str(details.get("increment")),
                    minvalue=_opt_str(details.get("minvalue")),
                    maxvalue=_opt_str(details.get("maxvalue")),
                    cycle=bool(details.get("cycle")),
                    raw=(change.raw or "").strip(),
                )
        elif op == "drop_sequence":
            if table:
                self.sequences.pop(table, None)
        elif op == "create_type":
            if table:
                self.types[table] = TypeDef(
                    name=table,
                    kind=str(details.get("kind") or "other"),
                    values=[str(v) for v in (details.get("values") or [])],
                    definition=str(details.get("definition") or ""),
                    raw=(change.raw or "").strip(),
                )
        elif op == "drop_type":
            if table:
                self.types.pop(table, None)
        elif op == "drop_table" and table:
            removed = self.tables.pop(table, None)
            if removed is not None:
                for index_name in removed.indexes:
                    self.indexes.pop(index_name, None)
        elif op == "rename_column" and table:
            old = next(iter(change.columns), None)
            new = (details.get("to") or "").lower()
            if old and new:
                target = self.tables.setdefault(table, TableDef(name=table))
                if old in target.columns:
                    target.columns[new] = target.columns.pop(old)
                else:
                    target.columns.setdefault(new, "")
                if old in target.column_details:
                    old_detail = target.column_details.pop(old)
                    if old_detail.get("generated"):
                        old_detail["generated"] = _replace_identifier(
                            str(old_detail["generated"]), old, new
                        )
                    target.column_details[new] = old_detail
                for col, cdetail in target.column_details.items():
                    if col != new and cdetail.get("generated"):
                        cdetail["generated"] = _replace_identifier(
                            str(cdetail["generated"]), old, new
                        )
                for cdetail in target.constraint_details:
                    cols = cdetail.get("columns") or []
                    if old in cols:
                        cdetail["columns"] = [new if c == old else c for c in cols]
                    if cdetail.get("definition"):
                        cdetail["definition"] = _replace_identifier(
                            str(cdetail["definition"]), old, new
                        )
                self._rename_column_in_indexes(table, old, new)
        elif op == "rename_table" and table:
            new = (details.get("to") or "").lower()
            if new:
                target = self.tables.pop(table, None)
                if target is not None:
                    target.name = new
                    self.tables[new] = target
                for index_def in self.indexes.values():
                    if index_def.table == table:
                        index_def.table = new
                        index_def.raw = ""

    def apply_all(self, changes: Iterable[SchemaChange]) -> "SchemaCatalog":
        for change in changes:
            self.apply(change)
        return self

    def _drop_column_from_indexes(self, table: str, column: str) -> None:
        for name in list(self.tables.get(table, TableDef(table)).indexes):
            index_def = self.indexes.get(name)
            if index_def and column in index_def.columns:
                index_def.columns = [c for c in index_def.columns if c != column]
                if index_def.terms:
                    index_def.terms = [
                        t
                        for t in index_def.terms
                        if not (t.get("kind") == "column" and t.get("column") == column)
                    ]
                index_def.raw = ""

    def _rename_column_in_indexes(self, table: str, old: str, new: str) -> None:
        for name in list(self.tables.get(table, TableDef(table)).indexes):
            index_def = self.indexes.get(name)
            if index_def is None:
                continue
            changed = False
            if old in index_def.columns:
                index_def.columns = [new if c == old else c for c in index_def.columns]
                changed = True
            for term in index_def.terms:
                if term.get("kind") == "column" and term.get("column") == old:
                    term["column"] = new
                    term["expression"] = new
                    changed = True
                elif term.get("expression"):
                    updated = _replace_identifier(str(term["expression"]), old, new)
                    if updated != term["expression"]:
                        term["expression"] = updated
                        if term.get("kind") == "expression" and term.get("column") == old:
                            term["column"] = new
                        changed = True
            if index_def.expressions:
                updated_expressions = [
                    _replace_identifier(str(expr), old, new) for expr in index_def.expressions
                ]
                if updated_expressions != index_def.expressions:
                    index_def.expressions = updated_expressions
                    changed = True
            if old in index_def.include:
                index_def.include = [new if c == old else c for c in index_def.include]
                changed = True
            if index_def.where:
                updated_where = _replace_identifier(index_def.where, old, new)
                if updated_where != index_def.where:
                    index_def.where = updated_where
                    changed = True
            if changed:
                index_def.raw = ""

    # -- queries -----------------------------------------------------------
    def index_for_column(self, table: str, column: str) -> list[IndexDef]:
        return [
            idx
            for idx in self.indexes.values()
            if idx.table == table and column in idx.columns
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tables": {
                name: {
                    "columns": dict(sorted(table.columns.items())),
                    "constraints": sorted(table.constraints),
                    "indexes": sorted(table.indexes),
                    "column_details": dict(sorted(table.column_details.items())),
                    "constraint_details": list(table.constraint_details),
                    "partition_by": table.partition_by,
                    "partition_of": table.partition_of,
                    "partition_bound": table.partition_bound,
                    "inherits": list(table.inherits),
                }
                for name, table in sorted(self.tables.items())
            },
            "indexes": {
                name: {
                    "table": idx.table,
                    "columns": idx.columns,
                    "unique": idx.unique,
                    "using": idx.using,
                    "where": idx.where,
                    "include": list(idx.include),
                    "expressions": list(idx.expressions),
                    "storage_parameters": dict(sorted(idx.storage_parameters.items())),
                }
                for name, idx in sorted(self.indexes.items())
            },
            "views": {
                name: {
                    "definition": view.definition,
                    "depends_on": list(view.depends_on),
                }
                for name, view in sorted(self.views.items())
            },
            "materialized_views": {
                name: {
                    "definition": view.definition,
                    "depends_on": list(view.depends_on),
                }
                for name, view in sorted(self.materialized_views.items())
            },
            "sequences": {
                name: {
                    "start": seq.start,
                    "increment": seq.increment,
                    "minvalue": seq.minvalue,
                    "maxvalue": seq.maxvalue,
                    "cycle": seq.cycle,
                }
                for name, seq in sorted(self.sequences.items())
            },
            "types": {
                name: {
                    "kind": type_def.kind,
                    "values": list(type_def.values),
                }
                for name, type_def in sorted(self.types.items())
            },
            "notes": list(self.notes),
        }


def _opt_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# Migration parsing helpers
# ---------------------------------------------------------------------------


def _change_signature(change: SchemaChange) -> tuple:
    return (
        change.operation,
        (change.table or "").lower(),
        (change.index or "").lower(),
        tuple(sorted(c.lower() for c in change.columns)),
        tuple(sorted(c.lower() for c in change.constraints)),
    )


def _statement_parse(
    sql_text: str,
    *,
    file: str,
    start_line: int,
) -> list[ParsedChange]:
    """Parse one top-level statement, including dynamic/conditional DDL."""
    parsed: list[ParsedChange] = []
    seen: set[tuple] = set()
    source_excerpt = " ".join(sql_text.split())[:500]
    try:
        with quiet_sqlglot():
            static_changes = parse_schema_changes(sql_text)
    except Exception:
        static_changes = []
    for change in static_changes:
        signature = _change_signature(change)
        if signature in seen:
            continue
        seen.add(signature)
        details = change.details or {}
        conditional = "IF NOT EXISTS" if details.get("if_not_exists") else None
        parsed.append(
            ParsedChange(
                change=change,
                file=file,
                line=start_line,
                dynamic=False,
                conditional=conditional,
            )
        )

    extraction = analyze_dynamic_sql(sql_text)
    for item in extraction.statements:
        try:
            with quiet_sqlglot():
                inner_changes = parse_schema_changes(item.sql)
        except Exception:
            inner_changes = []
        if not inner_changes:
            # Some dynamic DDL (e.g. REINDEX/VACUUM) has no catalog effect;
            # it is still surfaced through lock analysis.
            continue
        for change in inner_changes:
            signature = _change_signature(change)
            if signature in seen:
                # Static and dynamic parsing recovered the same change; keep
                # the static one but record that it was also found dynamically.
                for existing in parsed:
                    if _change_signature(existing.change) == signature:
                        existing.notes.extend(extraction.notes)
                        break
                continue
            seen.add(signature)
            change.raw = item.sql.strip()
            parsed.append(
                ParsedChange(
                    change=change,
                    file=file,
                    line=start_line + item.line_offset,
                    dynamic=item.dynamic,
                    conditional=item.conditional,
                    source_statement=source_excerpt,
                    notes=list(extraction.notes) + list(extraction.unresolved),
                )
            )
    if not parsed and extraction.notes:
        # Nothing parseable, but keep unresolved-dynamic information available
        # via the catalog-level helper below.
        pass
    return parsed


def parse_migration_text_with_notes(sql_text: str, file: str = "") -> tuple[list[ParsedChange], list[str]]:
    """Parse migration SQL and return recovered changes plus analysis notes."""
    parsed: list[ParsedChange] = []
    notes: list[str] = []
    try:
        statements = split_sql_statements(sql_text)
    except Exception:
        statements = []
    if statements:
        for statement in statements:
            if not statement.sql.strip():
                continue
            parsed.extend(
                _statement_parse(statement.sql, file=file, start_line=statement.start_line)
            )
        extraction = analyze_dynamic_sql(sql_text)
        notes.extend(extraction.notes)
        for unresolved in extraction.unresolved:
            notes.append(f"unresolved dynamic SQL: {unresolved}")
    else:
        parsed.extend(_statement_parse(sql_text, file=file, start_line=1))
        extraction = analyze_dynamic_sql(sql_text)
        notes.extend(extraction.notes)
        for unresolved in extraction.unresolved:
            notes.append(f"unresolved dynamic SQL: {unresolved}")
    return parsed, list(dict.fromkeys(notes))


def parse_migration_text(sql_text: str, file: str = "") -> list[ParsedChange]:
    """Parse migration SQL into located schema changes, statement by statement."""
    parsed, _notes = parse_migration_text_with_notes(sql_text, file=file)
    return parsed


def build_catalog(sources: Iterable[tuple[str, str]]) -> SchemaCatalog:
    """Build a catalog from ordered ``(relative_path, sql_text)`` pairs.

    Unresolved dynamic SQL and statements the static parser could not model
    are recorded in ``catalog.notes`` so callers can distinguish a confirmed
    empty catalog from an incomplete/uncertain one.
    """
    catalog = SchemaCatalog()
    for file_name, sql_text in sources:
        parsed, notes = parse_migration_text_with_notes(sql_text, file=file_name)
        for note in notes:
            entry = f"{file_name}: {note}" if file_name else note
            if entry not in catalog.notes:
                catalog.notes.append(entry)
        for item in parsed:
            catalog.apply(item.change)
            for note in item.notes:
                entry = f"{file_name}: {note}" if file_name else note
                if entry not in catalog.notes:
                    catalog.notes.append(entry)
    return catalog


def schema_version(sources: Iterable[tuple[str, str]]) -> str:
    """Stable content hash for a set of migration sources."""
    digest = hashlib.sha256()
    for path, sql_text in sources:
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(sql_text.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:12]


def migration_sources_from_paths(files: Iterable[Path], root: Optional[Path] = None) -> list[tuple[str, str]]:
    """Read migration files in order into ``(relative_path, sql_text)`` pairs."""
    sources: list[tuple[str, str]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            relative = path.resolve().relative_to(root.resolve()).as_posix() if root else path.as_posix()
        except (ValueError, OSError):
            relative = path.as_posix()
        sources.append((relative, text.lstrip("\ufeff")))
    return sources


# ---------------------------------------------------------------------------
# Catalog diff
# ---------------------------------------------------------------------------


def _normalize_expression(value: Optional[str]) -> str:
    """Loose normalization for structural expression/definition comparison."""
    import re

    text = str(value or "").strip().lower()
    text = text.rstrip(";").strip()
    text = re.sub(r"::[a-z][a-z0-9_ ]*(?:\([^)]*\))?(?:\[\])?", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    # PostgreSQL deparses expressions with extra parentheses and spacing
    # (``(price * (qty)::numeric)`` vs ``price * qty``). Structural comparison
    # only needs equivalence of the referenced tokens, so drop parentheses.
    text = re.sub(r"[()]", "", text)
    text = re.sub(r"\s*,\s*", ",", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_view_definition(value: Optional[str]) -> str:
    """Canonicalise a view definition across PostgreSQL deparser versions.

    PostgreSQL 16+ simplified view deparsing (for example omitting redundant
    table qualifiers and aliases), while 13-15 emit qualified column names and
    line breaks. Comparing those strings textually produces false
    ``view_changed`` drift on older supported servers, so parse both sides and
    canonicalise table aliases, qualifiers and casts before comparing.
    """
    text = str(value or "").strip()
    try:
        import sqlglot
        from sqlglot import exp
        from sqlglot.optimizer.qualify import qualify

        with quiet_sqlglot():
            tree = sqlglot.parse_one(text, read="postgres")
        if tree is None:
            return _normalize_expression(text)
        with quiet_sqlglot():
            tree = qualify(
                tree,
                dialect="postgres",
                validate_qualify_columns=False,
                quote_identifiers=False,
                identify=False,
                expand_alias_refs=False,
                expand_stars=False,
                canonicalize_table_aliases=True,
            )
        single_source = len(list(tree.find_all(exp.Table))) == 1 and not list(
            tree.find_all(exp.Join)
        )

        def _strip(node: Any) -> Any:
            if isinstance(node, exp.Cast):
                return node.this
            if single_source and isinstance(node, exp.Column) and node.table:
                node.set("table", None)
                node.set("db", None)
                node.set("catalog", None)
            return node

        tree = tree.transform(_strip)
        canonical = tree.sql(dialect="postgres", normalize=True, pretty=False, identify=False)
        return _normalize_expression(canonical)
    except Exception:
        return _normalize_expression(text)


def _normalize_partition_bound(value: Optional[str]) -> str:
    """Normalize partition bounds so PostgreSQL's deparsed timestamps compare equal."""
    import re

    text = _normalize_expression(value)
    text = re.sub(r"^for values\s+", "", text)
    # Collapse timestamp literals to their date part when present.
    text = re.sub(
        r"'(\d{4}-\d{2}-\d{2})[ t]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}(?::?\d{2})?)?'",
        r"'\1'",
        text,
    )
    return text


def diff_catalogs(previous: SchemaCatalog, current: SchemaCatalog) -> list[CatalogDelta]:
    """Compute deterministic, human-meaningful deltas from ``previous`` to ``current``."""
    deltas: list[CatalogDelta] = []

    for table in sorted(set(previous.tables) - set(current.tables)):
        deltas.append(CatalogDelta("table_dropped", table=table))
    for table in sorted(set(current.tables) - set(previous.tables)):
        table_def = current.tables[table]
        deltas.append(
            CatalogDelta(
                "table_added",
                table=table,
                columns=sorted(table_def.columns),
                constraints=sorted(table_def.constraints),
            )
        )

    for table in sorted(set(previous.tables) & set(current.tables)):
        old = previous.tables[table]
        new = current.tables[table]
        for column in sorted(set(old.columns) - set(new.columns)):
            deltas.append(CatalogDelta("column_dropped", table=table, columns=[column]))
        for column in sorted(set(new.columns) - set(old.columns)):
            deltas.append(
                CatalogDelta(
                    "column_added",
                    table=table,
                    columns=[column],
                    details={"type": new.columns.get(column, "")},
                )
            )
        for column in sorted(set(old.columns) & set(new.columns)):
            old_type = (old.columns.get(column) or "").strip()
            new_type = (new.columns.get(column) or "").strip()
            if old_type and new_type and old_type.lower() != new_type.lower():
                deltas.append(
                    CatalogDelta(
                        "column_type_changed",
                        table=table,
                        columns=[column],
                        details={"from": old_type, "to": new_type},
                    )
                )
            old_detail = old.column_details.get(column) or {}
            new_detail = new.column_details.get(column) or {}
            old_generated = old_detail.get("generated")
            new_generated = new_detail.get("generated")
            if (old_detail or new_detail) and _normalize_expression(old_generated) != _normalize_expression(new_generated):
                deltas.append(
                    CatalogDelta(
                        "column_generated_changed",
                        table=table,
                        columns=[column],
                        details={
                            "from": old_generated,
                            "to": new_generated,
                        },
                    )
                )
        for constraint in sorted(old.constraints - new.constraints):
            deltas.append(CatalogDelta("constraint_dropped", table=table, constraints=[constraint]))
        for constraint in sorted(new.constraints - old.constraints):
            deltas.append(CatalogDelta("constraint_added", table=table, constraints=[constraint]))

        # Partitioning / inheritance metadata (only reported when either side models it).
        old_partition = (
            _normalize_expression(old.partition_by).replace(" ", ""),
            (old.partition_of or "").lower(),
            _normalize_partition_bound(old.partition_bound),
        )
        new_partition = (
            _normalize_expression(new.partition_by).replace(" ", ""),
            (new.partition_of or "").lower(),
            _normalize_partition_bound(new.partition_bound),
        )
        if old_partition != new_partition and (
            any(old_partition) or any(new_partition)
        ):
            deltas.append(
                CatalogDelta(
                    "table_partition_changed",
                    table=table,
                    details={
                        "previous_partition_by": old.partition_by,
                        "previous_partition_of": old.partition_of,
                        "previous_partition_bound": old.partition_bound,
                        "partition_by": new.partition_by,
                        "partition_of": new.partition_of,
                        "partition_bound": new.partition_bound,
                    },
                )
            )
        old_inherits = sorted(i.lower() for i in old.inherits)
        new_inherits = sorted(i.lower() for i in new.inherits)
        if old_inherits != new_inherits:
            deltas.append(
                CatalogDelta(
                    "table_inheritance_changed",
                    table=table,
                    details={"from": old_inherits, "to": new_inherits},
                )
            )

    old_indexes = previous.indexes
    new_indexes = current.indexes

    def _index_details(idx: IndexDef, *, include_sql: bool = False) -> dict[str, Any]:
        details: dict[str, Any] = {
            "unique": idx.unique,
            "using": idx.using,
            "where": idx.where,
            "include": list(idx.include),
            "expressions": list(idx.expressions),
            "storage_parameters": dict(sorted(idx.storage_parameters.items())),
        }
        if include_sql:
            details["sql"] = idx.create_sql()
        return details

    for name in sorted(set(old_indexes) - set(new_indexes)):
        idx = old_indexes[name]
        deltas.append(
            CatalogDelta(
                "index_dropped",
                table=idx.table or None,
                index=name,
                columns=list(idx.columns),
                details=_index_details(idx),
                previous_sql=idx.create_sql(),
            )
        )
    for name in sorted(set(new_indexes) - set(old_indexes)):
        idx = new_indexes[name]
        deltas.append(
            CatalogDelta(
                "index_added",
                table=idx.table or None,
                index=name,
                columns=list(idx.columns),
                details=_index_details(idx, include_sql=True),
            )
        )
    for name in sorted(set(old_indexes) & set(new_indexes)):
        old_idx = old_indexes[name]
        new_idx = new_indexes[name]
        expressions_changed = [
            _normalize_expression(e) for e in old_idx.expressions
        ] != [_normalize_expression(e) for e in new_idx.expressions]
        if (
            old_idx.table != new_idx.table
            or [c.lower() for c in old_idx.columns] != [c.lower() for c in new_idx.columns]
            or old_idx.unique != new_idx.unique
            or old_idx.using != new_idx.using
            or _normalize_expression(old_idx.where) != _normalize_expression(new_idx.where)
            or [c.lower() for c in old_idx.include] != [c.lower() for c in new_idx.include]
            or expressions_changed
            or old_idx.storage_parameters != new_idx.storage_parameters
        ):
            # Include-predicate comparison gets a normalized pass to avoid false
            # positives from PostgreSQL's predicate deparsing.
            if (
                old_idx.table == new_idx.table
                and [c.lower() for c in old_idx.columns] == [c.lower() for c in new_idx.columns]
                and old_idx.unique == new_idx.unique
                and old_idx.using == new_idx.using
                and _normalize_expression(old_idx.where) == _normalize_expression(new_idx.where)
                and [c.lower() for c in old_idx.include] == [c.lower() for c in new_idx.include]
                and not expressions_changed
                and old_idx.storage_parameters == new_idx.storage_parameters
            ):
                continue
            deltas.append(
                CatalogDelta(
                    "index_changed",
                    table=new_idx.table or None,
                    index=name,
                    columns=list(new_idx.columns),
                    details={
                        "previous_columns": list(old_idx.columns),
                        "previous_table": old_idx.table,
                        "previous_sql": old_idx.create_sql(),
                        "sql": new_idx.create_sql(),
                        "previous_where": old_idx.where,
                        "where": new_idx.where,
                        "previous_include": list(old_idx.include),
                        "include": list(new_idx.include),
                        "previous_expressions": list(old_idx.expressions),
                        "expressions": list(new_idx.expressions),
                    },
                    previous_sql=old_idx.create_sql(),
                )
            )

    # ---- views / materialized views --------------------------------------
    for kind, old_views, new_views in (
        ("view", previous.views, current.views),
        ("materialized_view", previous.materialized_views, current.materialized_views),
    ):
        for name in sorted(set(old_views) - set(new_views)):
            deltas.append(CatalogDelta(f"{kind}_dropped", table=name))
        for name in sorted(set(new_views) - set(old_views)):
            deltas.append(
                CatalogDelta(
                    f"{kind}_added",
                    table=name,
                    details={"definition": new_views[name].definition},
                )
            )
        for name in sorted(set(old_views) & set(new_views)):
            if _normalize_view_definition(old_views[name].definition) != _normalize_view_definition(new_views[name].definition):
                deltas.append(
                    CatalogDelta(
                        f"{kind}_changed",
                        table=name,
                        details={
                            "from": old_views[name].definition,
                            "to": new_views[name].definition,
                        },
                    )
                )

    # ---- sequences --------------------------------------------------------
    for name in sorted(set(previous.sequences) - set(current.sequences)):
        deltas.append(CatalogDelta("sequence_dropped", table=name))
    for name in sorted(set(current.sequences) - set(previous.sequences)):
        seq = current.sequences[name]
        deltas.append(
            CatalogDelta(
                "sequence_added",
                table=name,
                details={"start": seq.start, "increment": seq.increment, "cycle": seq.cycle},
            )
        )
    for name in sorted(set(previous.sequences) & set(current.sequences)):
        old_seq = previous.sequences[name]
        new_seq = current.sequences[name]
        old_sig = (old_seq.start, old_seq.increment, old_seq.cycle)
        new_sig = (new_seq.start, new_seq.increment, new_seq.cycle)
        if old_sig != new_sig:
            deltas.append(
                CatalogDelta(
                    "sequence_changed",
                    table=name,
                    details={
                        "from": {"start": old_seq.start, "increment": old_seq.increment, "cycle": old_seq.cycle},
                        "to": {"start": new_seq.start, "increment": new_seq.increment, "cycle": new_seq.cycle},
                    },
                )
            )

    # ---- types / enums ----------------------------------------------------
    for name in sorted(set(previous.types) - set(current.types)):
        deltas.append(CatalogDelta("type_dropped", table=name))
    for name in sorted(set(current.types) - set(previous.types)):
        type_def = current.types[name]
        deltas.append(
            CatalogDelta(
                "type_added",
                table=name,
                details={"kind": type_def.kind, "values": list(type_def.values)},
            )
        )
    for name in sorted(set(previous.types) & set(current.types)):
        old_type = previous.types[name]
        new_type = current.types[name]
        if old_type.kind != new_type.kind or old_type.values != new_type.values:
            deltas.append(
                CatalogDelta(
                    "type_changed",
                    table=name,
                    details={
                        "from": {"kind": old_type.kind, "values": list(old_type.values)},
                        "to": {"kind": new_type.kind, "values": list(new_type.values)},
                    },
                )
            )
    return deltas


__all__ = [
    "CatalogDelta",
    "IndexDef",
    "ParsedChange",
    "SchemaCatalog",
    "SequenceDef",
    "TableDef",
    "TypeDef",
    "ViewDef",
    "build_catalog",
    "diff_catalogs",
    "migration_sources_from_paths",
    "parse_migration_text",
    "parse_migration_text_with_notes",
    "schema_version",
]
