"""Versioned schema catalog built from migration SQL.

The catalog is a lightweight in-memory model of tables, columns, indexes and
constraints reconstructed from migration files in order. Comparing two catalog
snapshots (for example the target branch and the PR head) produces precise
schema deltas, including *which table and columns a dropped index belonged to*,
which is information a single ``DROP INDEX`` statement does not contain.

This module deliberately reuses :func:`planguard.sql.dependencies.parse_schema_changes`
and the existing statement splitter rather than re-implementing SQL parsing.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from planguard.sql.dependencies import SchemaChange, parse_schema_changes
from planguard.sql.parser import split_sql_statements


@dataclass
class ParsedChange:
    """A :class:`SchemaChange` located in a migration file."""

    change: SchemaChange
    file: str
    line: Optional[int] = None


@dataclass
class IndexDef:
    name: str
    table: str
    columns: list[str] = field(default_factory=list)
    unique: bool = False
    using: str = "btree"
    where: Optional[str] = None
    raw: str = ""

    def create_sql(self) -> str:
        """Return executable SQL that (re)creates this index."""
        raw = (self.raw or "").strip()
        if raw and "create" in raw.lower():
            return raw if raw.endswith(";") else raw + ";"
        unique = "UNIQUE " if self.unique else ""
        columns = ", ".join(self.columns) if self.columns else "id"
        using = f" USING {self.using}" if self.using and self.using != "btree" else ""
        where = f" WHERE {self.where}" if self.where else ""
        return f"CREATE {unique}INDEX IF NOT EXISTS {self.name} ON {self.table}{using} ({columns}){where};"


@dataclass
class TableDef:
    name: str
    columns: dict[str, str] = field(default_factory=dict)
    constraints: set[str] = field(default_factory=set)
    indexes: set[str] = field(default_factory=set)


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
    """Tables, columns, indexes and constraints reconstructed from migrations."""

    def __init__(self) -> None:
        self.tables: dict[str, TableDef] = {}
        self.indexes: dict[str, IndexDef] = {}

    # -- construction ------------------------------------------------------
    def apply(self, change: SchemaChange) -> None:
        op = change.operation
        table = change.table.lower() if change.table else None
        if op == "create_table" and table:
            existing = self.tables.setdefault(table, TableDef(name=table))
            types = change.details.get("column_types") or {}
            for col in change.columns:
                existing.columns[col] = str(types.get(col, existing.columns.get(col, "")))
            existing.constraints |= {c for c in change.constraints if c}
        elif op == "alter_table" and table:
            target = self.tables.setdefault(table, TableDef(name=table))
            details = change.details or {}
            for col in details.get("added_columns") or []:
                target.columns[col] = str((details.get("added_column_types") or {}).get(col, ""))
            for col in details.get("dropped_columns") or []:
                target.columns.pop(col, None)
                self._drop_column_from_indexes(table, col)
            for col, dtype in (details.get("type_changes") or {}).items():
                if col in target.columns or not target.columns:
                    target.columns[col] = str(dtype)
            # Generic alter_table changes without structured details: add/keep columns.
            for col in change.columns:
                if col not in (details.get("dropped_columns") or []):
                    target.columns.setdefault(col, "")
        elif op == "add_constraint" and table:
            target = self.tables.setdefault(table, TableDef(name=table))
            target.constraints |= {c for c in change.constraints if c}
        elif op == "drop_constraint" and table:
            target = self.tables.get(table)
            if target is not None:
                target.constraints -= {c for c in change.constraints if c}
        elif op == "create_index":
            name = change.index.lower() if change.index else None
            if not name:
                return
            columns = list(change.details.get("index_columns_ordered") or sorted(change.columns))
            raw = change.raw.strip()
            if raw and not raw.rstrip().endswith(";"):
                raw += ";"
            index_def = IndexDef(
                name=name,
                table=table or "",
                columns=[c.lower() for c in columns],
                unique=bool(change.details.get("unique")),
                using=str(change.details.get("using") or "btree").lower(),
                where=change.details.get("where"),
                raw=raw,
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
        elif op == "drop_table" and table:
            removed = self.tables.pop(table, None)
            if removed is not None:
                for index_name in removed.indexes:
                    self.indexes.pop(index_name, None)
        elif op == "rename_column" and table:
            old = next(iter(change.columns), None)
            new = (change.details or {}).get("to")
            if old and new:
                target = self.tables.setdefault(table, TableDef(name=table))
                if old in target.columns:
                    target.columns[new] = target.columns.pop(old)
                else:
                    target.columns.setdefault(new, "")
                self._rename_column_in_indexes(table, old, new)
        elif op == "rename_table" and table:
            new = (change.details or {}).get("to")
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
                index_def.raw = ""

    def _rename_column_in_indexes(self, table: str, old: str, new: str) -> None:
        for name in list(self.tables.get(table, TableDef(table)).indexes):
            index_def = self.indexes.get(name)
            if index_def and old in index_def.columns:
                index_def.columns = [new if c == old else c for c in index_def.columns]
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
                }
                for name, idx in sorted(self.indexes.items())
            },
        }


# ---------------------------------------------------------------------------
# Migration parsing helpers
# ---------------------------------------------------------------------------


def parse_migration_text(sql_text: str, file: str = "") -> list[ParsedChange]:
    """Parse migration SQL into located schema changes, statement by statement."""
    parsed: list[ParsedChange] = []
    try:
        statements = split_sql_statements(sql_text)
    except Exception:
        statements = []
    if statements:
        for statement in statements:
            if not statement.sql.strip():
                continue
            for change in parse_schema_changes(statement.sql):
                parsed.append(ParsedChange(change=change, file=file, line=statement.start_line))
    else:
        for change in parse_schema_changes(sql_text):
            parsed.append(ParsedChange(change=change, file=file, line=None))
    return parsed


def build_catalog(sources: Iterable[tuple[str, str]]) -> SchemaCatalog:
    """Build a catalog from ordered ``(relative_path, sql_text)`` pairs."""
    catalog = SchemaCatalog()
    for _file, sql_text in sources:
        for parsed in parse_migration_text(sql_text):
            catalog.apply(parsed.change)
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
        sources.append((relative, text))
    return sources


# ---------------------------------------------------------------------------
# Catalog diff
# ---------------------------------------------------------------------------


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
        for constraint in sorted(old.constraints - new.constraints):
            deltas.append(CatalogDelta("constraint_dropped", table=table, constraints=[constraint]))
        for constraint in sorted(new.constraints - old.constraints):
            deltas.append(CatalogDelta("constraint_added", table=table, constraints=[constraint]))

    old_indexes = previous.indexes
    new_indexes = current.indexes
    for name in sorted(set(old_indexes) - set(new_indexes)):
        idx = old_indexes[name]
        deltas.append(
            CatalogDelta(
                "index_dropped",
                table=idx.table or None,
                index=name,
                columns=list(idx.columns),
                details={"unique": idx.unique, "using": idx.using, "where": idx.where},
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
                details={"unique": idx.unique, "using": idx.using, "where": idx.where, "sql": idx.create_sql()},
            )
        )
    for name in sorted(set(old_indexes) & set(new_indexes)):
        old_idx = old_indexes[name]
        new_idx = new_indexes[name]
        if (
            old_idx.table != new_idx.table
            or [c.lower() for c in old_idx.columns] != [c.lower() for c in new_idx.columns]
            or old_idx.unique != new_idx.unique
            or old_idx.using != new_idx.using
            or (old_idx.where or "") != (new_idx.where or "")
        ):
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
                    },
                    previous_sql=old_idx.create_sql(),
                )
            )
    return deltas


__all__ = [
    "CatalogDelta",
    "IndexDef",
    "ParsedChange",
    "SchemaCatalog",
    "TableDef",
    "build_catalog",
    "diff_catalogs",
    "migration_sources_from_paths",
    "parse_migration_text",
    "schema_version",
]
