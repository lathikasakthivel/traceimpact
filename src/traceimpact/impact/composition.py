"""Multi-fix composition: combine candidate fixes and analyse interactions.

A developer often has several plausible fixes (restore an index, refresh
statistics, create a covering index). Composing them is not simple string
concatenation: two candidates can create the same index, create and drop the
same index, duplicate identical definitions under different names, or run
ANALYZE before the DDL that changes the table.

:func:`compose_fix_candidates` builds a deterministic plan:

* every statement is parsed (reusing ``parse_schema_changes``) and classified;
* duplicate/redundant statements are removed from ``combined_sql`` with a
  warning and recorded in ``redundant_members``;
* contradictory intents are reported as errors so verification can refuse to
  apply a broken composition unless explicitly allowed;
* statements are ordered drops -> index creation -> ANALYZE -> other so a
  replace sequence (drop then create) is valid and statistics are refreshed
  last.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from traceimpact.impact.catalog import parse_migration_text
from traceimpact.models.impact import (
    CompositionIssue,
    CompositionMember,
    CompositionResult,
    FixCandidate,
)
from traceimpact.sql.dependencies import SchemaChange
from traceimpact.sql.parser import split_sql_statements

_INDEX_NAME_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"\"?([A-Za-z_][A-Za-z0-9_]*)\"?",
    re.IGNORECASE,
)
_ANALYZE_RE = re.compile(r"^\s*ANALYZE\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_.\"]*)", re.IGNORECASE)
_TABLE_RE = re.compile(
    r"\b(?:ON|TABLE|FROM|INTO|UPDATE)\s+(?:ONLY\s+)?\"?([A-Za-z_][A-Za-z0-9_.]*)",
    re.IGNORECASE,
)


@dataclass
class _Statement:
    sql: str
    member_index: int
    category: int
    creates: list[tuple[str, str, tuple]] = field(default_factory=list)
    drops: list[str] = field(default_factory=list)
    analyzes: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    redundant: bool = False


def _norm_where(value: Optional[str]) -> str:
    return " ".join(str(value or "").lower().split())


def _change_signature(change: SchemaChange, index_name: str) -> tuple:
    details = change.details or {}
    table = (change.table or "").split(".")[-1].lower()
    columns = tuple(c.lower() for c in (details.get("index_columns_ordered") or change.columns or []))
    return (
        table,
        columns,
        bool(details.get("unique")),
        str(details.get("using") or "btree").lower(),
        _norm_where(details.get("where")),
    )


def _classify_statement(sql: str, member_index: int) -> _Statement:
    item = _Statement(sql=sql.strip(), member_index=member_index, category=3)
    parsed_changes = []
    try:
        parsed_changes = parse_migration_text(sql)
    except Exception:
        parsed_changes = []
    for parsed in parsed_changes:
        change = parsed.change
        if change.operation == "create_index":
            name = (change.index or "").lower()
            if not name:
                match = _INDEX_NAME_RE.search(sql)
                name = match.group(1).lower() if match else ""
            if name:
                item.creates.append((name, _change_signature(change, name)[0], _change_signature(change, name)))
                item.category = min(item.category, 1)
                if change.table and change.table.lower() not in item.tables:
                    item.tables.append(change.table.lower())
        elif change.operation == "drop_index":
            name = (change.index or "").lower()
            if name:
                item.drops.append(name)
                item.category = 0
        elif change.operation == "analyze":
            table = (change.table or "").lower()
            if table:
                item.analyzes.append(table)
                item.category = min(item.category, 2)
    # ANALYZE is not a schema change for parse_schema_changes; detect it directly.
    match = _ANALYZE_RE.match(sql)
    if match and not item.analyzes:
        table = match.group(1).strip('"').lower()
        item.analyzes.append(table)
        item.category = min(item.category, 2)
        if table not in item.tables:
            item.tables.append(table)
    for table_match in _TABLE_RE.finditer(sql):
        table = table_match.group(1).split(".")[-1].strip('"').lower()
        if table and table not in item.tables:
            item.tables.append(table)
    return item


def compose_fix_sqls(
    members: Iterable[tuple[Optional[str], str, str, list[str], str]],
    *,
    allow_statements: bool = True,
) -> CompositionResult:
    """Compose ``(candidate_id, title, sql, target_queries, kind)`` members.

    ``kind`` is informational; the actual operations are derived from SQL.
    """
    member_rows = [m for m in members if (m[2] or "").strip()]
    result = CompositionResult()
    if not member_rows:
        result.compatible = False
        result.issues.append(
            CompositionIssue(severity="error", kind="empty", message="No fix SQL provided to compose.")
        )
        return result

    all_statements: list[_Statement] = []
    member_by_index: list[CompositionMember] = []
    seen_creates: dict[str, tuple[str, tuple, str]] = {}  # name -> (signature_repr, member_id)
    seen_signatures: dict[tuple, str] = {}  # signature -> index name
    seen_analyze: dict[str, str] = {}
    dropped_names: dict[str, str] = {}  # index name -> first member id that drops it

    def issue(severity: str, kind: str, message: str, member_ids: list[str] | None = None, identifier: Optional[str] = None) -> None:
        result.issues.append(
            CompositionIssue(
                severity=severity,
                kind=kind,
                message=message,
                member_ids=[m for m in (member_ids or []) if m],
                identifier=identifier,
            )
        )

    for index, (candidate_id, title, sql, targets, kind) in enumerate(member_rows):
        member_id = candidate_id or title or f"member-{index + 1}"
        statements: list[_Statement] = []
        try:
            split = [s.sql for s in split_sql_statements(sql) if s.sql.strip()]
        except Exception:
            split = [sql]
        for raw in split:
            statements.append(_classify_statement(raw, index))
        all_statements.extend(statements)
        member = CompositionMember(
            candidate_id=candidate_id,
            kind=kind,
            title=title,
            sql=sql.strip(),
            tables=sorted({t for s in statements for t in s.tables}),
            creates_indexes=sorted({name for s in statements for name, _table, _sig in s.creates}),
            drops_indexes=sorted({name for s in statements for name in s.drops}),
            analyzes_tables=sorted({t for s in statements for t in s.analyzes}),
            target_queries=list(targets),
            risk="low",
        )
        member_by_index.append(member)

        for statement in statements:
            # CREATE INDEX interactions
            for name, _table, signature in statement.creates:
                sig_repr = repr(signature)
                if name in seen_creates:
                    previous_sig, previous_id = seen_creates[name]
                    if previous_sig == sig_repr:
                        statement.redundant = True
                        issue(
                            "warning",
                            "duplicate_index",
                            f"Index '{name}' is created identically by {previous_id} and {member_id}; the duplicate statement was removed.",
                            [previous_id, member_id],
                            identifier=name,
                        )
                    else:
                        issue(
                            "error",
                            "index_name_conflict",
                            f"Index '{name}' is created with different definitions by {previous_id} and {member_id}.",
                            [previous_id, member_id],
                            identifier=name,
                        )
                else:
                    seen_creates[name] = (sig_repr, member_id)

                if name in dropped_names and not statement.redundant:
                    dropper = dropped_names.pop(name)
                    if dropper != member_id:
                        issue(
                            "warning",
                            "replace_sequence",
                            f"Index '{name}' is dropped by {dropper} and re-created by {member_id}; drop is ordered before create.",
                            [dropper, member_id],
                            identifier=name,
                        )

                if signature in seen_signatures and seen_signatures[signature] != name:
                    other_name = seen_signatures[signature]
                    if not statement.redundant:
                        statement.redundant = True
                        issue(
                            "warning",
                            "duplicate_index_definition",
                            f"Index '{name}' duplicates the definition of '{other_name}' (table {signature[0]}, columns {', '.join(signature[1])}); the duplicate statement was removed.",
                            [member_id],
                            identifier=name,
                        )
                elif signature not in seen_signatures:
                    seen_signatures[signature] = name

            # DROP INDEX interactions
            for name in statement.drops:
                if name in seen_creates:
                    creator = seen_creates[name][1]
                    if creator != member_id:
                        issue(
                            "error",
                            "create_drop_conflict",
                            f"{creator} creates index '{name}' but {member_id} drops it in the same composition.",
                            [creator, member_id],
                            identifier=name,
                        )
                dropped_names.setdefault(name, member_id)

            # ANALYZE interactions
            for table in statement.analyzes:
                if table in seen_analyze:
                    statement.redundant = True
                    issue(
                        "warning",
                        "duplicate_analyze",
                        f"ANALYZE {table} is requested by both {seen_analyze[table]} and {member_id}; the duplicate was removed.",
                        [seen_analyze[table], member_id],
                        identifier=table,
                    )
                else:
                    seen_analyze[table] = member_id

        # Mark members whose every statement was eliminated as redundant.
        member_statements = [s for s in all_statements if s.member_index == index]
        if member_statements and all(s.redundant for s in member_statements):
            result.redundant_members.append(member_id)
            result.interactions.append(
                f"Member {member_id} is fully redundant in this composition and was omitted."
            )

    _ = allow_statements

    # Order statements: drops -> index creation -> ANALYZE -> other, stable by input order.
    kept: list[_Statement] = []
    for order, statement in enumerate(all_statements):
        if statement.redundant:
            continue
        kept.append(statement)
    kept_sorted = sorted(
        enumerate(kept), key=lambda pair: (pair[1].category, pair[0])
    )
    pieces: list[str] = []
    for _idx, statement in kept_sorted:
        sql = statement.sql.strip()
        if not sql:
            continue
        if not sql.endswith(";"):
            sql += ";"
        pieces.append(sql)
    result.combined_sql = "\n".join(pieces) + ("\n" if pieces else "")
    result.members = member_by_index

    # Target queries: ordered union.
    targets: list[str] = []
    for _cid, _title, _sql, member_targets, _kind in member_rows:
        for query_id in member_targets:
            if query_id not in targets:
                targets.append(query_id)
    result.target_queries = targets
    result.expected_effects = [
        f"{m.kind or 'fix'}: {m.title}" for m in member_by_index if (m.candidate_id or m.title) not in result.redundant_members
    ]

    errors = [i for i in result.issues if i.severity == "error"]
    warnings = [i for i in result.issues if i.severity == "warning"]
    result.compatible = not errors and bool(result.combined_sql.strip())
    result.warnings = [i.message for i in warnings]
    creates = sum(len(s.creates) for s in kept)
    drops = sum(len(s.drops) for s in kept)
    analyzes = sum(len(s.analyzes) for s in kept)
    other = sum(1 for s in kept if s.category == 3)
    summary = f"{len(member_rows)} member(s), {len(pieces)} statement(s)"
    details = []
    if drops:
        details.append(f"{drops} drop(s)")
    if creates:
        details.append(f"{creates} index creation(s)")
    if analyzes:
        details.append(f"{analyzes} ANALYZE(s)")
    if other:
        details.append(f"{other} other statement(s)")
    if details:
        summary += " (" + ", ".join(details) + ")"
    result.interactions.insert(0, summary)
    if errors:
        result.interactions.append(f"{len(errors)} conflict(s) make this composition incompatible.")
    digest = hashlib.sha256(
        ("|".join(sorted(member_id for member_id in [m.candidate_id or m.title or "" for m in member_by_index])) + "\0" + result.combined_sql).encode("utf-8")
    ).hexdigest()[:12]
    result.id = f"composition-{digest}"
    return result


def compose_fix_candidates(candidates: list[FixCandidate]) -> CompositionResult:
    """Compose stored/generated :class:`FixCandidate` objects."""
    return compose_fix_sqls(
        [
            (
                candidate.id or None,
                candidate.title,
                candidate.sql or "",
                list(candidate.target_queries),
                candidate.kind,
            )
            for candidate in candidates
        ]
    )


def find_candidate(candidates: Iterable[FixCandidate], candidate_id: str) -> Optional[FixCandidate]:
    for candidate in candidates:
        if candidate.id == candidate_id:
            return candidate
    return None


__all__ = ["compose_fix_candidates", "compose_fix_sqls", "find_candidate"]
