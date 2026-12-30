"""Live schema introspection and drift detection.

Migrations describe the schema a database *should* have. This module compares
that expectation (reconstructed from migration SQL) with the schema a database
*actually* has (read from PostgreSQL catalogs) and explains each difference.

Two modes are supported by :func:`detect_schema_drift`:

* ``live`` (default): introspect the configured/target database read-only;
* ``replay=True``: create an isolated database from the same target, apply
  every migration there, and introspect it. This validates both the migration
  files and TraceImpact's static migration analysis against real execution,
  without touching the target database.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Optional

from traceimpact.adapters import create_adapter
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.seeding import apply_migrations, migration_files
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError
from traceimpact.impact.catalog import (
    SchemaCatalog,
    build_catalog,
    diff_catalogs,
    migration_sources_from_paths,
    schema_version,
)
from traceimpact.models.impact import SchemaDriftItem, SchemaDriftReport

_TYPE_ALIASES: dict[str, str] = {
    "int": "integer",
    "int4": "integer",
    "serial": "integer",
    "serial4": "integer",
    "int8": "bigint",
    "bigserial": "bigint",
    "serial8": "bigint",
    "int2": "smallint",
    "smallserial": "smallint",
    "serial2": "smallint",
    "bool": "boolean",
    "float8": "double precision",
    "float": "double precision",
    "float4": "real",
    "decimal": "numeric",
    "varchar": "character varying",
    "char": "character",
    "bpchar": "character",
    "timestamptz": "timestamp with time zone",
    "timestamp": "timestamp without time zone",
    "timetz": "time with time zone",
    "time": "time without time zone",
    "timestampz": "timestamp with time zone",
}

_TYPE_RE = re.compile(r"^([a-z][a-z0-9_ ]*?)(\s*\([^)]*\))?(\[\])?$")
_CAST_RE = re.compile(r"::[a-z][a-z0-9_ ]*(?:\([^)]*\))?(?:\[\])?")
_KNOWN_CONSTRAINT_KINDS = {
    "primary_key",
    "unique",
    "foreign_key",
    "check",
    "not_null",
    "exclusion",
}


def normalize_type(value: Optional[str]) -> str:
    """Normalise SQL type spellings so ``INT`` and ``integer`` compare equal."""
    text = " ".join(str(value or "").strip().lower().split())
    if not text:
        return ""
    match = _TYPE_RE.match(text)
    if not match:
        return text
    base = " ".join(match.group(1).split())
    args = re.sub(r"\s+", "", match.group(2) or "")
    suffix = match.group(3) or ""
    base = _TYPE_ALIASES.get(base, base)
    return f"{base}{args}{suffix}"


def _normalize_predicate(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = " ".join(str(value).lower().split())
    text = _CAST_RE.sub("", text)
    while text.startswith("(") and text.endswith(")") and len(text) > 1:
        inner = text[1:-1].strip()
        depth = 0
        balanced = True
        for ch in inner:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    balanced = False
                    break
        if not balanced or depth != 0:
            break
        text = inner
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def _normalized_catalog(catalog: SchemaCatalog) -> SchemaCatalog:
    clone = copy.deepcopy(catalog)
    for table in clone.tables.values():
        table.columns = {name: normalize_type(dtype) for name, dtype in table.columns.items()}
    for index in clone.indexes.values():
        index.where = _normalize_predicate(index.where)
        index.using = (index.using or "btree").lower()
        index.include = [c.lower() for c in index.include]
        index.expressions = [_normalize_predicate(expr) or "" for expr in index.expressions]
        index.columns = [c.lower() for c in index.columns]
    for table in clone.tables.values():
        if table.partition_by:
            table.partition_by = " ".join(str(table.partition_by).lower().split()).replace(" (", "(")
        if table.partition_bound:
            table.partition_bound = _normalize_predicate(table.partition_bound)
        table.inherits = sorted(i.lower() for i in table.inherits)
    return clone


def _partition_summary(details: dict[str, Any], prefix: str) -> Optional[str]:
    parts = []
    if details.get(f"{prefix}partition_by"):
        parts.append(f"PARTITION BY {details.get(f'{prefix}partition_by')}")
    if details.get(f"{prefix}partition_of"):
        parts.append(f"PARTITION OF {details.get(f'{prefix}partition_of')}")
    if details.get(f"{prefix}partition_bound"):
        parts.append(str(details.get(f"{prefix}partition_bound")))
    return " ".join(parts) or None


def catalog_version(catalog: SchemaCatalog) -> str:
    """Stable content hash for an introspected or reconstructed catalog."""
    payload = json.dumps(catalog.to_dict(), sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _resolve_migration_files(config: Config, root: Path, explicit: Optional[list[str | Path]]) -> list[Path]:
    if explicit:
        files: list[Path] = []
        for raw in explicit:
            path = Path(raw)
            if not path.is_absolute():
                candidate = root / path
                path = candidate if candidate.exists() else path
            if not path.is_file():
                raise BenchmarkError(f"Migration file not found: {raw}")
            files.append(path.resolve())
        return sorted(files, key=lambda p: p.name)
    files = migration_files(config)
    if not files:
        raise BenchmarkError(
            "No migration files found for schema drift comparison.",
            hint="Set benchmarks.migrations_dir in traceimpact.yml or pass --migration path/to/file.sql.",
        )
    return files


def _prepare_for_diff(expected: SchemaCatalog, live: SchemaCatalog) -> tuple[SchemaCatalog, SchemaCatalog]:
    """Avoid false drift when migrations only partially describe a table."""
    expected_copy = copy.deepcopy(expected)
    live_copy = copy.deepcopy(live)
    for table_name, table in expected_copy.tables.items():
        live_table = live_copy.tables.get(table_name)
        if live_table is None:
            continue
        if not table.columns:
            # The migration baseline did not create this table (for example it
            # only adds an index); columns and constraints are unknown, so
            # compare only the objects the migrations explicitly define.
            table.columns = dict(live_table.columns)
            table.constraints = set(live_table.constraints) | set(table.constraints)
    return _normalized_catalog(expected_copy), _normalized_catalog(live_copy)


def _drift_item(delta: Any) -> Optional[SchemaDriftItem]:
    op = delta.operation
    table = delta.table
    details = dict(delta.details or {})
    column = delta.columns[0] if delta.columns and op in {"column_dropped", "column_added", "column_type_changed"} else None
    constraint = delta.constraints[0] if delta.constraints else None
    index = delta.index

    if op == "table_dropped":
        return SchemaDriftItem(
            operation="table_dropped",
            direction="missing_in_live",
            table=table,
            risk="high",
            reason=f"Table '{table}' is defined by migrations but does not exist in the target schema.",
        )
    if op == "table_added":
        return SchemaDriftItem(
            operation="table_added",
            direction="extra_in_live",
            table=table,
            risk="low",
            reason=f"Table '{table}' exists in the target schema but is not created by the migrations.",
        )
    if op == "column_dropped":
        return SchemaDriftItem(
            operation="column_dropped",
            direction="missing_in_live",
            table=table,
            column=column,
            risk="high",
            reason=f"Column '{table}.{column}' is defined by migrations but missing in the target schema.",
        )
    if op == "column_added":
        return SchemaDriftItem(
            operation="column_added",
            direction="extra_in_live",
            table=table,
            column=column,
            actual=details.get("type"),
            risk="medium",
            reason=f"Column '{table}.{column}' exists in the target schema but is not defined by the migrations.",
        )
    if op == "column_type_changed":
        return SchemaDriftItem(
            operation="column_type_changed",
            direction="different",
            table=table,
            column=column,
            expected=details.get("from"),
            actual=details.get("to"),
            risk="high",
            reason=(
                f"Column '{table}.{column}' type differs: expected {details.get('from')!r}, "
                f"found {details.get('to')!r}."
            ),
        )
    if op == "index_dropped":
        return SchemaDriftItem(
            operation="index_dropped",
            direction="missing_in_live",
            table=table,
            index=index,
            expected=delta.previous_sql,
            risk="medium",
            reason=f"Index '{index}' on '{table}' is defined by migrations but missing in the target schema.",
        )
    if op == "index_added":
        return SchemaDriftItem(
            operation="index_added",
            direction="extra_in_live",
            table=table,
            index=index,
            actual=details.get("sql"),
            risk="low",
            reason=f"Index '{index}' on '{table}' exists in the target schema but is not defined by the migrations.",
        )
    if op == "index_changed":
        return SchemaDriftItem(
            operation="index_changed",
            direction="different",
            table=table,
            index=index,
            expected=delta.previous_sql,
            actual=details.get("sql"),
            risk="medium",
            reason=f"Index '{index}' on '{table}' has a different definition in the target schema.",
        )
    if op == "column_generated_changed":
        return SchemaDriftItem(
            operation="column_generated_changed",
            direction="different",
            table=table,
            column=column,
            expected=details.get("from"),
            actual=details.get("to"),
            risk="medium",
            reason=(
                f"Generated expression for '{table}.{column}' differs: expected "
                f"{details.get('from')!r}, found {details.get('to')!r}."
            ),
        )
    if op == "table_partition_changed":
        return SchemaDriftItem(
            operation="table_partition_changed",
            direction="different",
            table=table,
            expected=_partition_summary(details, "previous_"),
            actual=_partition_summary(details, ""),
            risk="medium",
            reason=f"Partitioning of table '{table}' differs between migrations and the target schema.",
        )
    if op == "table_inheritance_changed":
        return SchemaDriftItem(
            operation="table_inheritance_changed",
            direction="different",
            table=table,
            expected=", ".join(details.get("from") or []) or None,
            actual=", ".join(details.get("to") or []) or None,
            risk="low",
            reason=f"Table '{table}' inheritance parents differ between migrations and the target schema.",
        )
    object_messages = {
        "view": "View",
        "materialized_view": "Materialized view",
        "sequence": "Sequence",
        "type": "Type",
    }
    for kind, label in object_messages.items():
        if op == f"{kind}_dropped":
            return SchemaDriftItem(
                operation=op,
                direction="missing_in_live",
                table=table,
                risk="medium" if kind in {"view", "materialized_view"} else "low",
                reason=f"{label} '{table}' is defined by migrations but missing in the target schema.",
            )
        if op == f"{kind}_added":
            return SchemaDriftItem(
                operation=op,
                direction="extra_in_live",
                table=table,
                actual=str(details.get("definition") or details.get("sql") or "") or None,
                risk="low",
                reason=f"{label} '{table}' exists in the target schema but is not defined by the migrations.",
            )
        if op == f"{kind}_changed":
            if isinstance(details.get("from"), dict):
                expected = json.dumps(details.get("from"), sort_keys=True)
                actual = json.dumps(details.get("to"), sort_keys=True)
            else:
                expected = str(details.get("from") or "") or None
                actual = str(details.get("to") or "") or None
            return SchemaDriftItem(
                operation=op,
                direction="different",
                table=table,
                expected=expected,
                actual=actual,
                risk="low" if kind in {"sequence", "type"} else "medium",
                reason=f"{label} '{table}' has a different definition in the target schema.",
            )
    if op in {"constraint_dropped", "constraint_added"}:
        direction = "missing_in_live" if op == "constraint_dropped" else "extra_in_live"
        if direction == "extra_in_live" and (constraint or "").lower() not in _KNOWN_CONSTRAINT_KINDS:
            # Live constraint names (e.g. users_email_key) are implementation
            # details; only missing constraint kinds are actionable drift.
            return None
        label = constraint or "constraint"
        if op == "constraint_dropped":
            reason = (
                f"Constraint '{label}' on '{table}' is expected from migrations but missing in the target schema."
            )
        else:
            reason = (
                f"Constraint kind '{label}' exists on '{table}' in the target schema but is not defined by migrations."
            )
        return SchemaDriftItem(
            operation=op,
            direction=direction,
            table=table,
            constraint=constraint,
            risk="medium",
            reason=reason,
        )
    return None


def compare_catalogs(expected: SchemaCatalog, live: SchemaCatalog) -> list[SchemaDriftItem]:
    """Return schema drift items comparing migration expectations with live."""
    expected_norm, live_norm = _prepare_for_diff(expected, live)
    items: list[SchemaDriftItem] = []
    seen: set[tuple] = set()
    for delta in diff_catalogs(expected_norm, live_norm):
        item = _drift_item(delta)
        if item is None:
            continue
        key = (
            item.operation,
            item.direction,
            item.table,
            item.column,
            item.index,
            item.constraint,
            item.expected,
            item.actual,
        )
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
    severity_order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    items.sort(
        key=lambda i: (
            severity_order.get(i.risk, 9),
            i.table or "",
            i.column or "",
            i.index or "",
            i.operation,
        )
    )
    return items


def replay_catalog(
    config: Config,
    *,
    log: Optional[list[str]] = None,
) -> tuple[SchemaCatalog, Optional[str]]:
    """Apply all migrations in an isolated database and introspect the result.

    Requires isolation mode ``scratch`` or ``docker``. The base database is
    only used to create/drop the isolated database; migrations never run on it.
    """
    mode = (config.isolation.mode or "none").lower()
    if mode == "none":
        raise BenchmarkError(
            "Live migration replay requires database isolation.",
            hint="Set isolation.mode to 'scratch' or 'docker' (or run without --replay).",
        )
    base_dsn = config.database_url()
    if not base_dsn:
        raise BenchmarkError(
            "No database URL configured for migration replay.",
            hint="Set database.url or export TRACEIMPACT_DATABASE_URL.",
        )
    provider = create_isolation(config, base_dsn)
    log = log if log is not None else []
    with provider.session() as info:
        adapter = create_adapter(
            info.dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )
        adapter.connect()
        try:
            apply_migrations(adapter, config, log=log)
            adapter.execute("ANALYZE")
            catalog = adapter.introspect_catalog()
            server_version = adapter.server_version()
        finally:
            adapter.close()
    return catalog, server_version


def detect_schema_drift(
    config: Config,
    *,
    dsn_override: Optional[str] = None,
    migration_files_explicit: Optional[list[str | Path]] = None,
    schemas: Optional[list[str]] = None,
    replay: bool = False,
    adapter_factory: Optional[Callable[..., Any]] = None,
) -> SchemaDriftReport:
    """Compare expected (migration) and live (introspected) schemas."""
    root = Path(config.project_root or Path.cwd())
    files = _resolve_migration_files(config, root, migration_files_explicit)
    sources = migration_sources_from_paths(files, root)
    expected_catalog = build_catalog(sources)
    expected_version = schema_version(sources)
    notes: list[str] = []
    live_catalog: SchemaCatalog
    live_database: Optional[str] = None
    server_version: Optional[str] = None

    def masked(value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        return re.sub(r"(://[^:/@]+):([^@]+)@", r"\1:***@", value)

    if replay:
        live_catalog, server_version = replay_catalog(config, log=notes)
        live_database = f"isolated:{config.isolation.mode}"
        notes.append(
            f"Replayed {len(files)} migration file(s) in an isolated '{config.isolation.mode}' database and introspected the result."
        )
    else:
        base_dsn = config.database_url(dsn_override)
        if not base_dsn:
            raise BenchmarkError(
                "No database URL configured for schema drift detection.",
                hint="Set database.url, export TRACEIMPACT_DATABASE_URL, or pass --db.",
            )
        live_database = masked(base_dsn)
        make = adapter_factory or create_adapter
        adapter = make(
            base_dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )
        adapter.connect()
        try:
            live_catalog = adapter.introspect_catalog(schemas=schemas)
            try:
                server_version = adapter.server_version()
            except Exception:
                server_version = None
        finally:
            adapter.close()
        notes.append("Compared migrations with the live target database (read-only catalog queries).")

    for catalog_note in expected_catalog.notes:
        note = f"migration modeling note: {catalog_note}"
        if note not in notes:
            notes.append(note)
    for catalog_note in live_catalog.notes:
        note = f"live catalog note: {catalog_note}"
        if note not in notes:
            notes.append(note)
    items = compare_catalogs(expected_catalog, live_catalog)
    counts: dict[str, int] = {
        "items": len(items),
        "missing_in_live": sum(1 for i in items if i.direction == "missing_in_live"),
        "extra_in_live": sum(1 for i in items if i.direction == "extra_in_live"),
        "different": sum(1 for i in items if i.direction == "different"),
        "high": sum(1 for i in items if i.risk in {"high", "critical"}),
    }
    expected_tables = sorted(expected_catalog.tables)
    live_tables = sorted(live_catalog.tables)
    if items:
        summary = (
            f"Schema drift detected: {len(items)} difference(s) "
            f"({counts['missing_in_live']} missing in target, {counts['extra_in_live']} extra in target, "
            f"{counts['different']} different) between {len(files)} migration file(s) and the "
            f"{'replayed isolated schema' if replay else 'target database'}."
        )
    else:
        summary = (
            f"No schema drift: {len(expected_tables)} expected table(s) match the "
            f"{'replayed isolated schema' if replay else 'target database'}."
        )
    report = SchemaDriftReport(
        project=config.project,
        migrations_dir=config.benchmarks.migrations_dir,
        migrations_schema_version=expected_version,
        live_schema_version=catalog_version(live_catalog),
        live_database=live_database,
        server_version=server_version,
        drifted=bool(items),
        items=items,
        expected_tables=expected_tables,
        live_tables=live_tables,
        counts=counts,
        summary=summary,
        notes=notes,
        metadata={
            "mode": "replay" if replay else "live",
            "migration_files": [p.resolve().relative_to(root.resolve()).as_posix() if p.resolve().is_relative_to(root.resolve()) else p.as_posix() for p in files],
            "schemas": list(schemas or []),
            "expected_catalog": expected_catalog.to_dict(),
            "live_catalog": live_catalog.to_dict(),
        },
    )
    report.id = f"drift-{report.live_schema_version}"
    return report


__all__ = [
    "catalog_version",
    "compare_catalogs",
    "detect_schema_drift",
    "normalize_type",
    "replay_catalog",
]
