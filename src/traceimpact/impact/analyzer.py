"""Change-impact analysis: link code / SQL / schema changes to affected queries.

The analyzer is version-aware: it reconstructs schema catalogs for a previous
and a current migration state, diffs them, then walks a query dependency graph
(plus changed SQL files and changed application code) to explain *which* queries
are affected, *why*, and which ones need re-benchmarking first.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from traceimpact.code_attribution.extractor import extract_queries_from_tree
from traceimpact.code_attribution.mapper import attribute_changes, map_queries_to_code
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError
from traceimpact.git_utils import (
    changed_files as working_tree_changed_files,
    changed_files_from_ref,
    collect_git_info,
    file_at_ref,
    files_at_ref,
    is_git_repo,
    ref_exists,
)
from traceimpact.impact.candidates import assign_candidate_ids, generate_fix_candidates
from traceimpact.impact.catalog import (
    CatalogDelta,
    ParsedChange,
    build_catalog,
    diff_catalogs,
    migration_sources_from_paths,
    parse_migration_text_with_notes,
    schema_version,
)
from traceimpact.impact.locks import analyze_lock_risks
from traceimpact.models.benchmark import BenchmarkRun
from traceimpact.models.impact import (
    ImpactChange,
    ImpactRecord,
    QueryImpact,
    SourceReference,
)
from traceimpact.models.query import Query
from traceimpact.sql.dependencies import extract_dependencies
from traceimpact.sql.query_files import parse_query_text
from traceimpact.storage.ids import compute_impact_id

# ---------------------------------------------------------------------------
# Risk model
# ---------------------------------------------------------------------------

_RISK_SCORES: dict[str, tuple[float, str]] = {
    "table_dropped": (95.0, "critical"),
    "drop_table": (95.0, "critical"),
    "column_dropped": (90.0, "critical"),
    "drop_column": (90.0, "critical"),
    "rename_column": (95.0, "critical"),
    "rename_table": (95.0, "critical"),
    "index_dropped": (85.0, "critical"),
    "drop_index": (85.0, "critical"),
    "column_type_changed": (75.0, "high"),
    "index_changed": (70.0, "high"),
    "alter_table": (55.0, "medium"),
    "constraint_added": (50.0, "medium"),
    "add_constraint": (50.0, "medium"),
    "constraint_dropped": (45.0, "medium"),
    "drop_constraint": (45.0, "medium"),
    "index_added": (25.0, "low"),
    "create_index": (25.0, "low"),
    "column_added": (20.0, "low"),
    "add_column": (20.0, "low"),
    "table_added": (10.0, "low"),
    "create_table": (10.0, "low"),
}

_RISK_REASONS: dict[str, str] = {
    "table_dropped": "Table is dropped; queries referencing it will fail.",
    "column_dropped": "Column is dropped; queries referencing it will fail or change shape.",
    "column_type_changed": "Column type changed; casts, indexes and query plans may change and the table may be rewritten.",
    "rename_column": "Column was renamed; queries using the old name will fail.",
    "rename_table": "Table was renamed; queries using the old name will fail.",
    "index_dropped": "Index was dropped; queries relying on it may fall back to sequential scans.",
    "index_changed": "Index definition changed; planner access paths may change.",
    "index_added": "Index was added; planner may choose a different (usually cheaper) plan.",
    "column_added": "Column was added; SELECT * / ORM mappings and write paths may be affected.",
    "constraint_added": "Constraint was added; writes and validation may be affected.",
    "constraint_dropped": "Constraint was dropped; join elimination or data integrity assumptions may change.",
    "table_added": "New table added; queries referencing it are new.",
    "alter_table": "Table definition changed.",
}

_DML_RE = re.compile(r"\b(insert|update|delete|merge)\b", re.IGNORECASE)
_SELECT_STAR_RE = re.compile(r"\bselect\s+(?:distinct\s+)?(?:\w+\.)?\*", re.IGNORECASE)


def _risk_for(operation: str) -> tuple[float, str]:
    return _RISK_SCORES.get(operation, (45.0, "medium"))


def _priority(score: float) -> str:
    if score >= 80:
        return "critical"
    if score >= 60:
        return "high"
    if score >= 40:
        return "medium"
    return "low"


def _norm_path(path: str | Path, root: Path) -> str:
    p = Path(path)
    try:
        if not p.is_absolute():
            p = (root / p)
        return p.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        text = str(path).replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        return text


# ---------------------------------------------------------------------------
# Migration planning (previous vs current schema state)
# ---------------------------------------------------------------------------


@dataclass
class MigrationPlan:
    all_files: list[Path] = field(default_factory=list)
    changed_files: list[Path] = field(default_factory=list)
    previous_sources: list[tuple[str, str]] = field(default_factory=list)
    current_sources: list[tuple[str, str]] = field(default_factory=list)
    previous_schema_version: str = ""
    current_schema_version: str = ""
    mode: str = "none"  # base-ref | changed-files | latest | none
    notes: list[str] = field(default_factory=list)
    dynamic_notes: list[str] = field(default_factory=list)


def _filter_migration_paths(paths: list[Path], config: Config) -> list[Path]:
    pattern = config.benchmarks.migrations_pattern or "*.sql"
    include = config.benchmarks.migrations_include
    exclude = config.benchmarks.migrations_exclude
    result: list[Path] = []
    for path in paths:
        name = path.name
        if pattern and not fnmatch.fnmatch(name, pattern):
            continue
        if include and not any(fnmatch.fnmatch(name, pat) for pat in include):
            continue
        if exclude and any(fnmatch.fnmatch(name, pat) for pat in exclude):
            continue
        result.append(path)
    return sorted(result, key=lambda p: p.name)


def _configured_migration_files(config: Config) -> list[Path]:
    from traceimpact.benchmark.seeding import migration_files as configured_migration_files

    try:
        return configured_migration_files(config)
    except BenchmarkError:
        return []


def plan_migrations(
    config: Config,
    *,
    changed_migration_files: Optional[list[str | Path]] = None,
    base_ref: Optional[str] = None,
    head_ref: str = "HEAD",
    include_latest: bool = True,
) -> MigrationPlan:
    """Decide which migration snapshots represent "previous" and "current"."""
    root = Path(config.project_root or Path.cwd())
    all_files = _configured_migration_files(config)
    plan = MigrationPlan(all_files=all_files)
    if not all_files and not changed_migration_files:
        plan.notes.append("No migration files found (configure benchmarks.migrations_dir or pass --migration).")
        return plan

    if changed_migration_files:
        explicit: list[Path] = []
        for raw in changed_migration_files:
            path = Path(raw)
            if not path.is_absolute():
                candidate = (root / path)
                path = candidate if candidate.exists() else path.resolve()
            if not path.is_file():
                raise BenchmarkError(f"Migration file not found: {raw}")
            explicit.append(path.resolve())
        # Order changed files by filename and locate the snapshot window in the
        # configured migration sequence.
        explicit_sorted = sorted(explicit, key=lambda p: p.name)
        names = [p.name for p in explicit_sorted]
        all_names = [p.name for p in all_files]
        first_idx = min((all_names.index(n) for n in names if n in all_names), default=None)
        last_idx = max((all_names.index(n) for n in names if n in all_names), default=None)
        if first_idx is not None and last_idx is not None:
            previous_files = all_files[:first_idx]
            current_files = list(all_files[: last_idx + 1])
            # Include explicitly supplied files that are not in the configured list.
            for path in explicit_sorted:
                if path.name not in all_names:
                    current_files.append(path)
        else:
            previous_files = [p for p in all_files if p.name < names[0]]
            current_files = [p for p in all_files if p.name <= names[-1]] + [
                p for p in explicit_sorted if p not in all_files
            ]
        plan.changed_files = explicit_sorted
        plan.previous_sources = migration_sources_from_paths(sorted(previous_files, key=lambda p: p.name), root)
        plan.current_sources = migration_sources_from_paths(sorted(current_files, key=lambda p: p.name), root)
        plan.mode = "changed-files"
        plan.notes.append(
            "Compared schema state before the changed migration(s) with the state after them: "
            + ", ".join(_norm_path(p, root) for p in explicit_sorted)
        )
    elif base_ref and is_git_repo(root) and ref_exists(base_ref, cwd=root):
        migration_dir = config.benchmarks.migrations_dir
        base_rel = _norm_path(config.resolved_path(migration_dir), root) if migration_dir else ""
        base_names = [
            f
            for f in files_at_ref(base_ref, base_rel, cwd=root)
            if fnmatch.fnmatch(Path(f).name, config.benchmarks.migrations_pattern or "*.sql")
        ]
        include = config.benchmarks.migrations_include
        exclude = config.benchmarks.migrations_exclude
        if include:
            base_names = [f for f in base_names if any(fnmatch.fnmatch(Path(f).name, p) for p in include)]
        if exclude:
            base_names = [f for f in base_names if not any(fnmatch.fnmatch(Path(f).name, p) for p in exclude)]
        base_names.sort(key=lambda f: Path(f).name)
        previous_sources: list[tuple[str, str]] = []
        for rel in base_names:
            text = file_at_ref(base_ref, rel, cwd=root)
            if text is not None:
                previous_sources.append((rel, text))
        current_sources = migration_sources_from_paths(all_files, root)
        current_by_name = {Path(rel).name: rel for rel, _ in current_sources}
        previous_by_name = {Path(rel).name: rel for rel, _ in previous_sources}
        changed_paths: list[Path] = []
        for name in sorted(set(current_by_name) | set(previous_by_name)):
            if name not in previous_by_name or name not in current_by_name:
                rel = current_by_name.get(name) or previous_by_name.get(name)
                if rel:
                    changed_paths.append(Path(rel))
            elif _source_text(current_sources, current_by_name[name]) != _source_text(
                previous_sources, previous_by_name[name]
            ):
                changed_paths.append(Path(current_by_name[name]))
        plan.changed_files = changed_paths
        plan.previous_sources = previous_sources
        plan.current_sources = current_sources
        plan.mode = "base-ref"
        plan.notes.append(f"Compared migrations at base ref '{base_ref}' with the working tree.")
    else:
        if base_ref and not (is_git_repo(root) and ref_exists(base_ref, cwd=root)):
            plan.notes.append(f"Base ref '{base_ref}' is not a git ref; falling back to changed/latest migration detection.")
        detected: list[Path] = []
        if is_git_repo(root) and all_files:
            migration_dir = config.benchmarks.migrations_dir
            rel_dir = _norm_path(config.resolved_path(migration_dir), root) if migration_dir else ""
            candidate_base = base_ref
            if not candidate_base:
                if ref_exists(config.ci.baseline, cwd=root):
                    candidate_base = config.ci.baseline
                elif ref_exists("HEAD", cwd=root):
                    candidate_base = "HEAD"
            if candidate_base:
                changed = changed_files_from_ref(candidate_base, paths=[rel_dir] if rel_dir else None, cwd=root)
                changed_names = {Path(c).name for c in changed}
                detected = [p for p in all_files if p.name in changed_names]
        if detected:
            detected_sorted = _filter_migration_paths(detected, config)
            names = [p.name for p in detected_sorted]
            all_names = [p.name for p in all_files]
            first_idx = min((all_names.index(n) for n in names if n in all_names), default=0)
            last_idx = max((all_names.index(n) for n in names if n in all_names), default=len(all_files) - 1)
            plan.changed_files = detected_sorted
            plan.previous_sources = migration_sources_from_paths(all_files[:first_idx], root)
            plan.current_sources = migration_sources_from_paths(all_files[: last_idx + 1], root)
            plan.mode = "changed-files"
            plan.notes.append(
                "Detected changed migration(s): " + ", ".join(_norm_path(p, root) for p in detected_sorted)
            )
        elif all_files and include_latest:
            # No pending migration changes: analyse the latest migration by default.
            plan.changed_files = [all_files[-1]]
            plan.previous_sources = migration_sources_from_paths(all_files[:-1], root)
            plan.current_sources = migration_sources_from_paths(all_files, root)
            plan.mode = "latest"
            plan.notes.append(
                "No changed migrations detected; analysing the latest migration: "
                + _norm_path(all_files[-1], root)
            )
        else:
            plan.mode = "none"
            plan.notes.append("No changed migrations detected.")
    plan.previous_schema_version = schema_version(plan.previous_sources)
    plan.current_schema_version = schema_version(plan.current_sources)
    return plan


def _source_text(sources: list[tuple[str, str]], rel: str) -> str:
    for path, text in sources:
        if path == rel:
            return text
    return ""


# ---------------------------------------------------------------------------
# Impact change construction
# ---------------------------------------------------------------------------


def _locate(
    parsed_changed: list[ParsedChange],
    *,
    operations: set[str],
    table: Optional[str] = None,
    index: Optional[str] = None,
    column: Optional[str] = None,
    constraint: Optional[str] = None,
) -> Optional[ParsedChange]:
    for item in parsed_changed:
        change = item.change
        if change.operation not in operations:
            continue
        if table and (change.table or "").lower() != table.lower():
            continue
        if index and (change.index or "").lower() != index.lower():
            continue
        if column and column.lower() not in {c.lower() for c in change.columns}:
            continue
        if constraint and constraint.lower() not in {c.lower() for c in change.constraints}:
            continue
        return item
    return None


def _impact_change_from_delta(delta: CatalogDelta, parsed_changed: list[ParsedChange]) -> ImpactChange:
    operation = delta.operation
    score, risk = _risk_for(operation)
    table = delta.table
    located: Optional[ParsedChange] = None
    if operation == "index_dropped":
        located = _locate(parsed_changed, operations={"drop_index"}, index=delta.index)
    elif operation == "index_added":
        located = _locate(parsed_changed, operations={"create_index"}, index=delta.index)
    elif operation == "index_changed":
        located = _locate(parsed_changed, operations={"create_index"}, index=delta.index) or _locate(
            parsed_changed, operations={"drop_index"}, index=delta.index
        )
    elif operation == "table_dropped":
        located = _locate(parsed_changed, operations={"drop_table"}, table=table)
    elif operation == "table_added":
        located = _locate(parsed_changed, operations={"create_table"}, table=table)
    elif operation == "column_dropped":
        column = delta.columns[0] if delta.columns else None
        located = _locate(parsed_changed, operations={"alter_table"}, table=table, column=column) or _locate(
            parsed_changed, operations={"drop_table"}, table=table
        )
    elif operation == "column_added":
        column = delta.columns[0] if delta.columns else None
        located = _locate(parsed_changed, operations={"alter_table"}, table=table, column=column)
    elif operation == "column_type_changed":
        column = delta.columns[0] if delta.columns else None
        located = _locate(parsed_changed, operations={"alter_table"}, table=table, column=column)
    elif operation == "constraint_added":
        constraint = delta.constraints[0] if delta.constraints else None
        located = _locate(parsed_changed, operations={"add_constraint", "alter_table"}, table=table, constraint=constraint)
    elif operation == "constraint_dropped":
        constraint = delta.constraints[0] if delta.constraints else None
        located = _locate(parsed_changed, operations={"drop_constraint", "alter_table"}, table=table, constraint=constraint)

    raw = located.change.raw if located else ""
    details = dict(delta.details or {})
    if delta.previous_sql:
        details["previous_sql"] = delta.previous_sql
    reason = _RISK_REASONS.get(operation, f"Schema operation: {operation}.")
    if operation == "index_dropped" and delta.columns:
        reason += f" Index columns: {', '.join(delta.columns)}."
    if operation == "column_type_changed":
        reason += f" {details.get('from', '?')} → {details.get('to', '?')}."
    if located is not None and located.dynamic:
        details["dynamic"] = True
        reason += " Recovered from dynamic/conditional migration SQL, so it may not execute on every run."
    if located is not None and located.conditional:
        details["conditional"] = located.conditional
        if not located.dynamic:
            reason += f" Guarded by {located.conditional}."
    if located is not None and located.source_statement:
        details["source_statement"] = located.source_statement
    return ImpactChange(
        operation=operation,
        table=table,
        columns=list(delta.columns),
        index=delta.index,
        index_columns=list(delta.columns) if delta.index else [],
        constraints=list(delta.constraints),
        file=located.file if located else None,
        line=located.line if located else None,
        raw=raw or (delta.previous_sql or ""),
        risk=risk,
        risk_score=score,
        reason=reason,
        details=details,
        prior_definition=delta.previous_sql,
    )


_OP_ALIASES = {
    "drop_index": "index_dropped",
    "create_index": "index_added",
    "drop_table": "table_dropped",
    "create_table": "table_added",
    "drop_constraint": "constraint_dropped",
    "add_constraint": "constraint_added",
    "add_column": "column_added",
    "drop_column": "column_dropped",
}


def _change_key(
    operation: str,
    table: Optional[str],
    index: Optional[str],
    columns: Optional[list[str]],
    constraints: Optional[list[str]] = None,
) -> tuple[str, str, str]:
    op = _OP_ALIASES.get(operation, operation)
    if index:
        # Index names are unique per schema; the raw DROP INDEX statement does
        # not carry the table, so table is not part of the key.
        return (op, "", index.lower())
    if constraints:
        ident = "|".join(sorted(c.lower() for c in constraints))
    elif columns:
        ident = columns[0].lower()
    else:
        ident = ""
    return (op, (table or "").lower(), ident)


def _dedupe_renames(changes: list[ImpactChange]) -> list[ImpactChange]:
    """Drop column/table drop+add deltas already explained by a rename."""
    column_renames: dict[str, set[str]] = {}
    table_renames: set[tuple[str, str]] = set()
    for change in changes:
        if change.operation == "rename_column" and change.table:
            names = {c.lower() for c in change.columns}
            target = str(change.details.get("to") or "").lower()
            if target:
                names.add(target)
            column_renames.setdefault(change.table.lower(), set()).update(names)
        elif change.operation == "rename_table" and change.table:
            target = str(change.details.get("to") or "").lower()
            if target:
                table_renames.add((change.table.lower(), target))
    result: list[ImpactChange] = []
    for change in changes:
        table = (change.table or "").lower()
        if change.operation in {"column_dropped", "column_added"} and change.columns:
            renamed = column_renames.get(table, set())
            if any(col.lower() in renamed for col in change.columns):
                continue
        if change.operation == "table_dropped" and any(old == table for old, _new in table_renames):
            continue
        if change.operation == "table_added" and any(new == table for _old, new in table_renames):
            continue
        result.append(change)
    return result


def _raw_fallback_changes(
    parsed_changed: list[ParsedChange],
    existing: list[ImpactChange],
) -> list[ImpactChange]:
    """Add rename operations and any raw changes the catalog diff did not cover."""
    covered_keys: set[tuple[str, str, str]] = {
        _change_key(change.operation, change.table, change.index, change.columns, change.constraints)
        for change in existing
    }
    results: list[ImpactChange] = []

    def add(operation: str, item: ParsedChange, columns: list[str], index: Optional[str] = None, constraints: Optional[list[str]] = None) -> None:
        score, risk = _risk_for(operation)
        change = item.change
        table = change.table
        key = _change_key(operation, table, index, columns, constraints)
        if key in covered_keys:
            return
        covered_keys.add(key)
        reason = _RISK_REASONS.get(operation, f"Schema operation: {operation}.")
        details = dict(change.details or {})
        if item.dynamic:
            details["dynamic"] = True
            reason += " Recovered from dynamic/conditional migration SQL, so it may not execute on every run."
        if item.conditional:
            details["conditional"] = item.conditional
            if not item.dynamic:
                reason += f" Guarded by {item.conditional}."
        if item.source_statement:
            details["source_statement"] = item.source_statement
        results.append(
            ImpactChange(
                operation=operation,
                table=table,
                columns=list(columns),
                index=index,
                index_columns=list(columns) if index else [],
                constraints=list(constraints or []),
                file=item.file,
                line=item.line,
                raw=change.raw,
                risk=risk,
                risk_score=score,
                reason=reason,
                details=details,
            )
        )

    for item in parsed_changed:
        change = item.change
        op = change.operation
        if op in {"rename_column", "rename_table"}:
            add(op, item, sorted(change.columns))
        elif op == "drop_index":
            add("index_dropped", item, [], index=change.index)
        elif op == "create_index":
            add("index_added", item, sorted(change.columns), index=change.index)
        elif op == "drop_table":
            add("table_dropped", item, [])
        elif op == "create_table":
            add("table_added", item, sorted(change.columns))
        elif op == "drop_constraint":
            add("constraint_dropped", item, [], constraints=sorted(change.constraints))
        elif op == "add_constraint":
            add("constraint_added", item, sorted(change.columns), constraints=sorted(change.constraints))
        elif op == "alter_table":
            details = change.details or {}
            if details.get("dropped_columns"):
                for column in details["dropped_columns"]:
                    add("column_dropped", item, [column])
            if details.get("type_changes"):
                for column, _dtype in details["type_changes"].items():
                    add("column_type_changed", item, [column])
            if details.get("added_columns"):
                for column in details["added_columns"]:
                    add("column_added", item, [column])
    return results


def _build_impact_changes(
    plan: MigrationPlan, root: Path
) -> tuple[list[ImpactChange], list[str], list]:
    previous_catalog = build_catalog(plan.previous_sources)
    current_catalog = build_catalog(plan.current_sources)
    deltas = diff_catalogs(previous_catalog, current_catalog)

    parsed_changed: list[ParsedChange] = []
    changed_rels: list[str] = []
    dynamic_notes: list[str] = []
    lock_risks: list = []
    for path in plan.changed_files:
        rel = _norm_path(path, root)
        changed_rels.append(rel)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        file_changes, notes = parse_migration_text_with_notes(text, file=rel)
        parsed_changed.extend(file_changes)
        for note in notes:
            dynamic_notes.append(f"{rel}: {note}")
        lock_risks.extend(analyze_lock_risks(text, file=rel))
    plan.dynamic_notes = list(dict.fromkeys(dynamic_notes))

    changes = [_impact_change_from_delta(delta, parsed_changed) for delta in deltas]
    changes.extend(_raw_fallback_changes(parsed_changed, changes))
    # If no catalog delta was found (for example a migration that only touches
    # objects absent from the reconstructed catalog), fall back to raw changes.
    if not changes and parsed_changed:
        changes.extend(_raw_fallback_changes(parsed_changed, []))
    changes = _dedupe_renames(changes)
    changes.sort(key=lambda c: (-c.risk_score, c.operation, c.table or "", c.index or ""))
    return changes, changed_rels, lock_risks


# ---------------------------------------------------------------------------
# Query attribution
# ---------------------------------------------------------------------------


def _source_ref_from_query(query: Query, root: Path) -> list[SourceReference]:
    if not query.source_file:
        return []
    return [
        SourceReference(
            file=_norm_path(query.source_file, root),
            line=query.source_line,
            kind="query_file",
            match_type="source",
            note=query.name or "",
        )
    ]


def _change_overlap(change: ImpactChange, deps, query_sql: str) -> tuple[float, list[str], bool]:
    """Score how strongly a query is affected by one schema change.

    Returns ``(score, reasons, requires_rebenchmark)``. A score of 0 means the
    query is not affected by this change.
    """
    table = (change.table or "").lower()
    if not table or table not in deps.tables:
        return 0.0, [], False
    query_columns = set(deps.columns)
    referenced = {c for c in change.columns if f"{table}.{c.lower()}" in query_columns}
    index_cols = [c.lower() for c in (change.index_columns or change.columns)]
    plan_columns = set(deps.filters) | set(deps.joins) | set(deps.order_by) | set(deps.group_by)
    plan_overlap = sorted(c for c in index_cols if f"{table}.{c}" in plan_columns or f"{table}.{c}" in query_columns)
    op = change.operation
    reasons: list[str] = []

    if op in {"table_dropped", "drop_table"}:
        return 95.0, [f"Query reads table '{table}', which is dropped by {change.file or 'the migration'}."], True
    if op in {"rename_table"}:
        new_name = (change.details or {}).get("to", "")
        return (
            95.0,
            [f"Query reads table '{table}', which is renamed to '{new_name}'."],
            True,
        )
    if op in {"rename_column"}:
        old = change.columns[0] if change.columns else ""
        new = (change.details or {}).get("to", "")
        if f"{table}.{old.lower()}" in query_columns:
            return 95.0, [f"Query references column '{table}.{old}', renamed to '{new}'."], True
        return 20.0, [f"Column rename on '{table}' does not touch referenced columns."], False
    if op in {"column_dropped", "drop_column"}:
        dropped = [c for c in change.columns if f"{table}.{c.lower()}" in query_columns]
        if dropped:
            reasons.append(
                f"Query references dropped column(s) {', '.join(f'{table}.{c}' for c in dropped)}."
            )
            return 95.0, reasons, True
        if _SELECT_STAR_RE.search(query_sql):
            reasons.append(f"Query selects * from '{table}', whose columns changed ({', '.join(change.columns)}).")
            return 75.0, reasons, True
        reasons.append(f"Table '{table}' dropped column(s) {', '.join(change.columns)} not referenced directly.")
        return 45.0, reasons, True
    if op == "column_type_changed":
        changed_cols = change.columns or []
        if referenced:
            reasons.append(
                f"Query references {', '.join(f'{table}.{c}' for c in sorted(referenced))}, whose type changed."
            )
            return 80.0, reasons, True
        reasons.append(f"Column type changed on '{table}' ({', '.join(changed_cols)}).")
        return 35.0, reasons, False
    if op == "column_added":
        if _SELECT_STAR_RE.search(query_sql):
            reasons.append(f"Query selects * from '{table}', which gained column(s) {', '.join(change.columns)}.")
            return 55.0, reasons, True
        return 15.0, [f"Column added to '{table}' ({', '.join(change.columns)}); query columns unchanged."], False
    if op in {"index_dropped", "drop_index"}:
        index_label = change.index or "index"
        if plan_overlap:
            reasons.append(
                f"Query filters/joins/orders on {', '.join(f'{table}.{c}' for c in plan_overlap)}, "
                f"covered by dropped index '{index_label}'."
            )
            return 88.0, reasons, True
        reasons.append(
            f"Index '{index_label}' on '{table}' ({', '.join(index_cols)}) was dropped; query reads '{table}'."
        )
        return 68.0, reasons, True
    if op == "index_changed":
        reasons.append(f"Index '{change.index}' on '{table}' changed definition ({', '.join(index_cols)}).")
        return (78.0 if plan_overlap else 60.0), reasons, True
    if op in {"index_added", "create_index"}:
        if plan_overlap:
            reasons.append(
                f"New index '{change.index}' on '{table}' ({', '.join(index_cols)}) overlaps query "
                f"columns {', '.join(f'{table}.{c}' for c in plan_overlap)}; the planner may choose a new plan."
            )
            return 45.0, reasons, True
        return 0.0, [], False
    if op in {"constraint_added", "add_constraint"}:
        label = ", ".join(change.constraints) or "constraint"
        if _DML_RE.search(query_sql):
            return 58.0, [f"Query modifies '{table}', which gained constraint(s) {label}."], True
        return 22.0, [f"Constraint(s) {label} added to '{table}'; read-only query may still see plan changes."], False
    if op in {"constraint_dropped", "drop_constraint"}:
        label = ", ".join(change.constraints) or "constraint"
        return 42.0, [f"Constraint(s) {label} dropped from '{table}'; join elimination / integrity assumptions may change."], True
    if op in {"table_added", "create_table"}:
        return 20.0, [f"Query references newly created table '{table}'."], False
    if op == "alter_table":
        return 50.0, [f"Table '{table}' was altered by {change.file or 'a migration'}."], True
    return 30.0, [f"Schema change '{op}' on '{table}'."], True


def _changed_sql_matches(
    root: Path,
    queries: list[Query],
    changed_sql_files: list[str],
    migration_rels: set[str],
    query_source_rels: set[str],
) -> tuple[list[str], dict[str, list[str]]]:
    """Detect changed non-migration SQL files and match them to queries."""
    changed_sql_queries: list[str] = []
    file_matches: dict[str, list[str]] = {}
    by_id = {q.id: q for q in queries}
    by_fp = {q.fingerprint: q for q in queries if q.fingerprint}
    for rel in changed_sql_files:
        if rel in migration_rels:
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            parsed = parse_query_text(text, source_file=str(path))
        except Exception:
            continue
        matched: list[str] = []
        for item in parsed:
            target = None
            if item.comment_qid and item.comment_qid in by_id:
                target = by_id[item.comment_qid]
            elif item.id in by_id:
                target = by_id[item.id]
            elif item.fingerprint and item.fingerprint in by_fp:
                target = by_fp[item.fingerprint]
            if target is not None:
                matched.append(target.id)
                if target.id not in changed_sql_queries:
                    changed_sql_queries.append(target.id)
        if matched:
            file_matches[rel] = sorted(set(matched))
    return changed_sql_queries, file_matches


def _code_attribution(
    config: Config,
    root: Path,
    queries: list[Query],
    normalized_changed: set[str],
) -> tuple[dict[str, list[SourceReference]], dict[str, list[str]], dict[str, Any]]:
    """Map queries to application code and attribute changed code files."""
    if not queries:
        return {}, {}, {"changed_code_files": [], "query_changes": {}}
    roots = [str(config.resolved_path(p)) for p in (config.code.roots or ["."])]
    try:
        extracted = extract_queries_from_tree(roots, languages=config.code.languages, exclude=config.code.exclude)
    except Exception:
        extracted = []
    if not extracted:
        return {}, {}, {"changed_code_files": [], "query_changes": {}}
    links = map_queries_to_code(queries, extracted)
    attribution = attribute_changes(
        links,
        changed=sorted(normalized_changed),
        project_root=str(root),
    )
    refs_by_query: dict[str, list[SourceReference]] = {}
    for query in queries:
        link = links.get(query.id)
        if link is None or not link.extracted:
            continue
        refs: list[SourceReference] = []
        for item in link.extracted:
            refs.append(
                SourceReference(
                    file=_norm_path(item.source_file, root),
                    line=item.source_line,
                    function=item.function,
                    class_name=item.class_name,
                    kind=item.kind,
                    orm=item.orm,
                    match_type=link.match_type,
                    note=item.description or (item.model or ""),
                )
            )
        refs_by_query[query.id] = refs
    changed_code_files = sorted(
        {_norm_path(path, root) for paths in attribution.query_changes.values() for path in paths}
    )
    summary = {
        "changed_code_files": changed_code_files,
        "query_changes": {
            qid: sorted({_norm_path(p, root) for p in paths})
            for qid, paths in attribution.query_changes.items()
        },
        "extracted_queries": len(extracted),
        "linked_queries": sum(1 for link in links.values() if link.extracted),
    }
    return refs_by_query, attribution.query_changes, summary


def analyze_impact(
    config: Config,
    queries: list[Query],
    *,
    changed_files: Optional[list[str]] = None,
    changed_migration_files: Optional[list[str | Path]] = None,
    base_ref: Optional[str] = None,
    head_ref: str = "HEAD",
    include_code: bool = True,
    store: Any = None,
    latest_run: Optional[BenchmarkRun] = None,
    persist: bool = False,
    include_latest: bool = True,
) -> ImpactRecord:
    """Analyse which queries are affected by the current code / SQL / schema change set."""
    root = Path(config.project_root or Path.cwd())
    explicit_migrations = changed_migration_files
    if (
        changed_files is not None
        and explicit_migrations is None
        and not (base_ref and is_git_repo(root) and ref_exists(base_ref, cwd=root))
    ):
        # When the caller supplies the exact change set, only migrations in
        # that set are relevant; never fall back to "latest migration".
        all_migration_files = _configured_migration_files(config)
        migration_by_rel = {_norm_path(path, root): path for path in all_migration_files}
        explicit_migrations = [
            migration_by_rel[rel]
            for rel in (_norm_path(path, root) for path in changed_files)
            if rel in migration_by_rel
        ]
    if changed_files is not None and not explicit_migrations and not (
        base_ref and is_git_repo(root) and ref_exists(base_ref, cwd=root)
    ):
        all_migration_files = _configured_migration_files(config)
        sources = migration_sources_from_paths(all_migration_files, root)
        plan = MigrationPlan(
            all_files=all_migration_files,
            previous_sources=list(sources),
            current_sources=list(sources),
        )
        plan.mode = "none"
        plan.notes.append("No changed migrations in the supplied change set.")
        plan.previous_schema_version = schema_version(plan.previous_sources)
        plan.current_schema_version = schema_version(plan.current_sources)
    else:
        plan = plan_migrations(
            config,
            changed_migration_files=explicit_migrations,
            base_ref=base_ref,
            head_ref=head_ref,
            include_latest=include_latest,
        )
    changes, migration_rels, lock_risks = _build_impact_changes(plan, root)
    migration_rel_set = set(migration_rels)

    git = collect_git_info(root)
    if changed_files is None:
        if base_ref and is_git_repo(root):
            detected = changed_files_from_ref(base_ref, cwd=root)
        elif is_git_repo(root):
            detected = working_tree_changed_files(root)
        else:
            detected = []
        changed_files = detected
    normalized_changed = {_norm_path(path, root) for path in changed_files}
    normalized_changed |= migration_rel_set

    # Changed SQL files: non-migration .sql files in the change set.
    changed_sql_files = sorted(
        rel for rel in normalized_changed if rel.lower().endswith(".sql") and rel not in migration_rel_set
    )
    query_source_rels = {
        _norm_path(q.source_file, root) for q in queries if q.source_file
    }
    changed_sql_queries, changed_sql_matches = _changed_sql_matches(
        root, queries, changed_sql_files, migration_rel_set, query_source_rels
    )

    # Application code attribution.
    if include_code:
        code_refs, code_changes, code_summary = _code_attribution(config, root, queries, normalized_changed)
    else:
        code_refs, code_changes, code_summary = {}, {}, {"changed_code_files": [], "query_changes": {}}

    # Group changes by table for fast lookup.
    changes_by_table: dict[str, list[ImpactChange]] = {}
    for change in changes:
        if change.table:
            changes_by_table.setdefault(change.table.lower(), []).append(change)

    query_impacts: list[QueryImpact] = []
    unaffected: list[str] = []
    for query in queries:
        deps = extract_dependencies(query.id, query.sql)
        score = 0.0
        reasons: list[str] = []
        operations: list[str] = []
        affected_tables: set[str] = set()
        affected_columns: set[str] = set()
        affected_indexes: set[str] = set()
        affected_constraints: set[str] = set()
        migration_files_hit: set[str] = set()
        requires = False

        for table in sorted(deps.tables):
            for change in changes_by_table.get(table, []):
                change_score, change_reasons, change_requires = _change_overlap(change, deps, query.sql)
                if change_score <= 0:
                    continue
                score = max(score, change_score)
                if change_score >= 40:
                    # Stronger signals also raise the aggregate score modestly.
                    score = min(98.0, score + 2.0)
                reasons.extend(change_reasons)
                operations.append(change.operation)
                affected_tables.add(table)
                affected_columns.update(f"{table}.{c}" for c in change.columns if c)
                if change.index:
                    affected_indexes.add(change.index)
                affected_constraints.update(change.constraints)
                if change.file:
                    migration_files_hit.add(change.file)
                requires = requires or change_requires

        source_rels = {_norm_path(q.source_file, root) for q in [query] if q.source_file}
        changed_query_file = bool(source_rels & normalized_changed)
        if changed_query_file:
            score = max(score, 78.0)
            reasons.append(f"Query SQL file changed: {', '.join(sorted(source_rels & normalized_changed))}.")
            requires = True
        if query.id in changed_sql_queries:
            score = max(score, 82.0)
            matched_files = [f for f, ids in changed_sql_matches.items() if query.id in ids]
            reasons.append(f"Query SQL changed in {', '.join(matched_files)}.")
            requires = True

        changed_code_files = sorted(
            {_norm_path(p, root) for p in code_changes.get(query.id, [])}
        )
        if changed_code_files:
            score = max(score, 58.0)
            reasons.append(f"Application code executing this query changed: {', '.join(changed_code_files)}.")
            requires = True

        # Deduplicate while preserving order.
        reasons = list(dict.fromkeys(reasons))
        operations = list(dict.fromkeys(operations))
        refs = _source_ref_from_query(query, root) + code_refs.get(query.id, [])
        seen_refs: set[tuple[str, Optional[int], str]] = set()
        unique_refs: list[SourceReference] = []
        for ref in refs:
            key = (ref.file, ref.line, ref.kind)
            if key in seen_refs:
                continue
            seen_refs.add(key)
            unique_refs.append(ref)

        if score <= 0 and not reasons:
            unaffected.append(query.id)
            continue

        priority = _priority(score)
        query_impacts.append(
            QueryImpact(
                query_id=query.id,
                query_name=query.name,
                query_fingerprint=query.fingerprint,
                sql=query.sql,
                priority=priority,
                priority_score=round(score, 2),
                requires_rebenchmark=requires,
                affected_tables=sorted(affected_tables),
                affected_columns=sorted(affected_columns),
                affected_indexes=sorted(affected_indexes),
                affected_constraints=sorted(affected_constraints),
                operations=operations,
                reasons=reasons,
                source_references=unique_refs,
                migration_files=sorted(migration_files_hit),
                changed_query_file=changed_query_file or query.id in changed_sql_queries,
                changed_code_files=changed_code_files,
                tags=dict(query.tags),
            )
        )

    query_impacts.sort(key=lambda q: (-q.priority_score, q.query_id))

    # Build the persistent record id from the content-addressed inputs.
    change_signatures = [
        "|".join(
            [
                c.operation,
                c.table or "",
                c.index or "",
                ",".join(sorted(c.columns)),
                c.raw[:120],
            ]
        )
        for c in changes
    ]
    record_id = compute_impact_id(
        schema_version=plan.current_schema_version,
        previous_schema_version=plan.previous_schema_version,
        git_commit=git.commit,
        query_fingerprints=[q.fingerprint for q in queries if q.fingerprint],
        changes=change_signatures,
    )
    record = ImpactRecord(
        id=record_id,
        project=config.project,
        environment=config.project,
        git_commit=git.commit,
        git_branch=git.branch,
        base_ref=base_ref,
        head_ref=head_ref,
        schema_version=plan.current_schema_version,
        previous_schema_version=plan.previous_schema_version,
        config_hash=config.config_hash(),
        migration_files=migration_rels,
        changed_files=sorted(normalized_changed),
        changes=changes,
        affected_queries=query_impacts,
        unaffected_query_ids=sorted(unaffected),
        changed_sql_queries=changed_sql_queries,
        lock_risks=lock_risks,
        dynamic_notes=list(plan.dynamic_notes),
        code_attribution=code_summary,
        metadata={
            "migration_plan": {
                "mode": plan.mode,
                "all_files": [_norm_path(p, root) for p in plan.all_files],
                "changed_files": migration_rels,
                "notes": plan.notes,
                "dynamic_notes": list(plan.dynamic_notes),
                "previous_schema_version": plan.previous_schema_version,
                "current_schema_version": plan.current_schema_version,
            },
            "changed_sql_files": changed_sql_files,
            "changed_sql_matches": changed_sql_matches,
            "query_source_files": sorted(query_source_rels),
            "git_commit": git.commit,
            "git_branch": git.branch,
        },
    )

    # Candidate fixes (hypotheses to verify later).
    run = latest_run
    if run is None and store is not None:
        try:
            recent = store.list_runs(limit=1)
            if recent:
                run = store.get_run(recent[0]["id"])
        except Exception:
            run = None
    record.fix_candidates = generate_fix_candidates(record, config=config, queries=queries, run=run)
    assign_candidate_ids(record)

    counts = {
        "changes": len(changes),
        "affected_queries": len(query_impacts),
        "unaffected_queries": len(unaffected),
        "critical": sum(1 for q in query_impacts if q.priority == "critical"),
        "high": sum(1 for q in query_impacts if q.priority == "high"),
        "medium": sum(1 for q in query_impacts if q.priority == "medium"),
        "low": sum(1 for q in query_impacts if q.priority == "low"),
        "requires_rebenchmark": sum(1 for q in query_impacts if q.requires_rebenchmark),
        "fix_candidates": len(record.fix_candidates),
        "changed_sql_queries": len(changed_sql_queries),
    }
    record.counts = counts
    if changes:
        top = query_impacts[0] if query_impacts else None
        summary = (
            f"{len(changes)} schema change(s) affect {len(query_impacts)} of {len(queries)} query(ies); "
            f"{counts['requires_rebenchmark']} require re-benchmarking"
        )
        if top is not None:
            summary += f"; highest priority: {top.query_id} ({top.priority}, score {top.priority_score:.0f})"
        record.summary = summary + "."
    elif query_impacts:
        top = query_impacts[0]
        record.summary = (
            f"No schema changes detected; {len(query_impacts)} of {len(queries)} query(ies) affected by SQL/code changes; "
            f"highest priority: {top.query_id} ({top.priority})."
        )
    else:
        record.summary = (
            f"No schema, SQL or code changes affect the {len(queries)} configured query(ies)."
        )

    if persist and store is not None:
        store.save_impact(record)
    return record


__all__ = [
    "MigrationPlan",
    "analyze_impact",
    "plan_migrations",
]
