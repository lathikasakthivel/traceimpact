"""Generate candidate fixes worth verifying for an impact record.

Candidates are *hypotheses* derived from schema changes, affected queries and
the most recent measured plans. They are not applied or trusted until
``traceimpact verify`` evaluates them against a real database.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

from traceimpact.config import Config
from traceimpact.models.benchmark import BenchmarkRun
from traceimpact.models.impact import FixCandidate, ImpactRecord
from traceimpact.models.query import Query

_INDEX_NAME_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"\"?([A-Za-z_][A-Za-z0-9_]*)\"?",
    re.IGNORECASE,
)


def _index_name_from_sql(sql: str) -> Optional[str]:
    match = _INDEX_NAME_RE.search(sql or "")
    return match.group(1).lower() if match else None


def _norm_index_columns(columns: list[str]) -> tuple[str, ...]:
    result: list[str] = []
    for col in columns:
        value = str(col).lower().strip()
        value = re.sub(r"\s+(?:asc|desc)(?:\s+nulls\s+(?:first|last))?$", "", value).strip()
        result.append(value)
    return tuple(result)


def _candidate_key(kind: str, sql: Optional[str], target_queries: list[str]) -> str:
    payload = "|".join([kind, (sql or "").strip().lower(), ",".join(sorted(target_queries))])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return cleaned[:40] or "fix"


def assign_candidate_ids(record: ImpactRecord) -> None:
    """Give every candidate a deterministic, stable id tied to the impact record."""
    base = record.id or "impact"
    seen: dict[str, int] = {}
    for index, candidate in enumerate(record.fix_candidates):
        key = _candidate_key(candidate.kind, candidate.sql, candidate.target_queries)
        suffix = f"{_slug(candidate.kind)}_{key}"
        count = seen.get(suffix, 0) + 1
        seen[suffix] = count
        candidate.id = f"{base}-{suffix}" if count == 1 else f"{base}-{suffix}-{count}"


def _affected_queries_for_table(record: ImpactRecord, table: Optional[str]) -> list[str]:
    if not table:
        return []
    table = table.lower()
    return [
        q.query_id
        for q in sorted(record.affected_queries, key=lambda item: item.priority_score, reverse=True)
        if table in {t.lower() for t in q.affected_tables}
    ]


def _latest_run_recommendations(
    record: ImpactRecord,
    queries: list[Query],
    run: Optional[BenchmarkRun],
) -> list[tuple[dict[str, Any], list[str]]]:
    """Run the existing index advisor on a stored run, restricted to affected queries."""
    if run is None or not record.affected_queries:
        return []
    from traceimpact.analysis.index_advisor import recommend_indexes
    from traceimpact.cli.helpers import existing_indexes_from_run, relation_stats_from_run
    from traceimpact.benchmark.write_cost import apply_heuristic_write_cost

    affected_ids = set(record.affected_query_ids())
    affected_bases = {re.sub(r"#\d+$", "", qid) for qid in affected_ids}
    relevant = [q for q in queries if q.id in affected_ids or q.id in affected_bases]
    if not relevant:
        return []
    plans = {
        m.query_id: m.plan
        for m in run.queries
        if m.plan is not None
        and (m.query_id in affected_ids or re.sub(r"#\d+$", "", m.query_id) in affected_bases)
    }
    if not plans:
        return []
    params_by_query = {
        m.query_id: dict(m.params)
        for m in run.queries
        if m.query_id in affected_ids or re.sub(r"#\d+$", "", m.query_id) in affected_bases
    }
    existing = existing_indexes_from_run(run)
    report = recommend_indexes(
        relevant,
        plans=plans,
        existing_indexes=existing,
        adapter=None,
        use_hypopg=False,
        params_by_query=params_by_query,
    )
    stats = relation_stats_from_run(run)
    results: list[tuple[dict[str, Any], list[str]]] = []
    for rec in report.recommendations:
        rel = stats.get(rec.table)
        if rel is not None:
            existing_for_table = sum(1 for i in existing if i.table.lower() == rec.table.lower())
            apply_heuristic_write_cost(
                rec,
                table_size_bytes=rel.total_size_bytes,
                row_count=rel.estimated_rows,
                existing_index_count=existing_for_table,
            )
        targets = [
            qid
            for qid in rec.related_queries
            if qid in affected_ids or re.sub(r"#\d+$", "", qid) in affected_bases
        ]
        if not targets:
            targets = _affected_queries_for_table(record, rec.table)
        if not targets or not rec.sql:
            continue
        results.append(
            (
                {
                    "table": rec.table,
                    "columns": rec.columns,
                    "reason": rec.reason,
                    "benefit": rec.benefit,
                    "confidence": rec.confidence,
                    "sql": rec.sql,
                    "write_overhead_pct": rec.write_overhead_pct,
                    "storage_estimate_mb": rec.storage_estimate_mb,
                    "tradeoffs": list(rec.tradeoffs),
                },
                targets,
            )
        )
    return results


def generate_fix_candidates(
    record: ImpactRecord,
    *,
    config: Config,
    queries: list[Query],
    run: Optional[BenchmarkRun] = None,
) -> list[FixCandidate]:
    """Derive candidate fixes from schema changes and the latest measured plans."""
    candidates: list[FixCandidate] = []
    seen_sql: set[str] = set()
    seen_index_names: set[str] = set()
    seen_index_signatures: set[tuple[str, tuple[str, ...]]] = set()

    def remember_index(sql: Optional[str], table: Optional[str], columns: list[str]) -> None:
        name = _index_name_from_sql(sql or "")
        if name:
            seen_index_names.add(name)
        if table and columns:
            seen_index_signatures.add((table.lower(), _norm_index_columns(columns)))

    # 1. Dropped / changed indexes: restoring the previous definition is the
    #    most direct hypothesis and can be verified with real measurements.
    for change in record.changes:
        if change.operation in {"index_dropped", "drop_index"}:
            sql = (change.prior_definition or change.details.get("previous_sql") or "").strip()
            if not sql and change.table and change.columns:
                cols = ", ".join(change.columns)
                unique = "UNIQUE " if change.details.get("unique") else ""
                sql = f"CREATE {unique}INDEX IF NOT EXISTS {change.index or 'idx_restored'} ON {change.table} ({cols});"
            if not sql:
                continue
            key = sql.strip().lower()
            if key in seen_sql:
                continue
            seen_sql.add(key)
            remember_index(sql, change.table, change.index_columns or change.columns)
            targets = _affected_queries_for_table(record, change.table)
            rationale = [
                f"Migration dropped index '{change.index or 'unknown'}'"
                + (f" on {change.table}" if change.table else "")
                + (f" ({', '.join(change.columns)})" if change.columns else "")
                + "."
            ]
            rationale.append(
                "Restoring the previous index definition tests whether the regression is caused by the lost access path."
            )
            candidates.append(
                FixCandidate(
                    kind="restore_index",
                    title=f"Restore index {change.index or 'on ' + (change.table or 'table')}",
                    description=f"Recreate the index removed by {change.file or 'the migration'}.",
                    sql=sql,
                    migration_file=change.file,
                    target_queries=targets,
                    expected_effect="Restore the previous index scan plan and p95 latency for affected queries.",
                    risk="low",
                    requires_isolation=True,
                    rationale=rationale,
                    source="schema-change",
                    metadata={"index": change.index, "table": change.table, "columns": change.columns},
                )
            )
        elif change.operation == "index_changed":
            sql = str(change.details.get("previous_sql") or "").strip()
            if sql:
                key = sql.strip().lower()
                if key not in seen_sql:
                    seen_sql.add(key)
                    remember_index(sql, change.table, change.index_columns or change.columns)
                    candidates.append(
                        FixCandidate(
                            kind="restore_index",
                            title=f"Restore previous definition of {change.index}",
                            description=f"Index '{change.index}' changed in {change.file or 'a migration'}.",
                            sql=sql,
                            migration_file=change.file,
                            target_queries=_affected_queries_for_table(record, change.table),
                            expected_effect="Restore the index definition queries were planned against.",
                            risk="low",
                            requires_isolation=True,
                            rationale=[
                                f"Index '{change.index}' changed columns/options.",
                                "Recreating the previous definition isolates whether the index change caused the regression.",
                            ],
                            source="schema-change",
                            metadata={"index": change.index, "table": change.table},
                        )
                    )
        elif change.operation == "column_type_changed" and change.table:
            sql = f"ANALYZE {change.table};"
            key = sql.lower()
            if key not in seen_sql:
                seen_sql.add(key)
                candidates.append(
                    FixCandidate(
                        kind="analyze",
                        title=f"Refresh statistics for {change.table}",
                        description=(
                            f"Column {', '.join(change.columns)} changed type in {change.file or 'a migration'}; "
                            "refresh planner statistics before re-planning."
                        ),
                        sql=sql,
                        migration_file=change.file,
                        target_queries=_affected_queries_for_table(record, change.table),
                        expected_effect="Give the planner accurate statistics after the type change.",
                        risk="low",
                        requires_isolation=True,
                        rationale=[
                            f"Column type changed on '{change.table}' ({', '.join(change.columns)}).",
                            "Stale statistics after DDL can cause poor row estimates.",
                        ],
                        source="schema-change",
                        metadata={"table": change.table},
                    )
                )

    # 2. Latest measured plans: reuse the existing index advisor for affected
    #    queries that still show a problem in the most recent benchmark run.
    for rec, targets in _latest_run_recommendations(record, queries, run):
        sql = rec["sql"].strip()
        key = sql.lower()
        if key in seen_sql:
            continue
        index_name = _index_name_from_sql(sql)
        signature = (str(rec["table"]).lower(), _norm_index_columns(rec.get("columns") or []))
        if (index_name and index_name in seen_index_names) or signature in seen_index_signatures:
            continue
        seen_sql.add(key)
        if index_name:
            seen_index_names.add(index_name)
        seen_index_signatures.add(signature)
        overhead = rec.get("write_overhead_pct")
        risk = "medium" if overhead is not None and overhead > 30 else "low"
        rationale = [rec.get("reason") or "Index advisor recommendation from measured plans."]
        for note in rec.get("tradeoffs") or []:
            rationale.append(str(note))
        candidates.append(
            FixCandidate(
                kind="create_index",
                title=f"Create index on {rec['table']} ({', '.join(rec['columns'])})",
                description=rec.get("reason") or "Recommended by the index advisor from measured plans.",
                sql=sql,
                target_queries=targets,
                expected_effect=(
                    f"Reduce scan cost for affected queries (heuristic benefit: {rec.get('benefit', 'medium')})."
                ),
                risk=risk,
                requires_isolation=True,
                rationale=rationale,
                source="index-advisor",
                metadata={
                    "table": rec["table"],
                    "columns": rec["columns"],
                    "benefit": rec.get("benefit"),
                    "confidence": rec.get("confidence"),
                    "write_overhead_pct": overhead,
                    "storage_estimate_mb": rec.get("storage_estimate_mb"),
                },
            )
        )

    # 3. Row-estimate diagnostics from the latest run: ANALYZE is cheap to test.
    if run is not None:
        affected_ids = set(record.affected_query_ids())
        tables_for_analyze: set[str] = set()
        for metrics in run.queries:
            if metrics.query_id not in affected_ids and re.sub(r"#\d+$", "", metrics.query_id) not in affected_ids:
                continue
            if metrics.plan is None:
                continue
            for node in metrics.plan.walk():
                if node.relation_name and node.plan_rows and node.actual_rows:
                    ratio = max(
                        node.actual_rows / max(node.plan_rows, 1),
                        node.plan_rows / max(node.actual_rows, 1),
                    )
                    if ratio >= 10:
                        tables_for_analyze.add(node.relation_name.lower())
        for table in sorted(tables_for_analyze):
            sql = f"ANALYZE {table};"
            key = sql.lower()
            if key in seen_sql:
                continue
            seen_sql.add(key)
            candidates.append(
                FixCandidate(
                    kind="analyze",
                    title=f"Refresh statistics for {table}",
                    description=f"Planner row estimates for '{table}' were off by 10x or more in the latest run.",
                    sql=sql,
                    target_queries=_affected_queries_for_table(record, table),
                    expected_effect="Improve row estimates and potentially restore a better plan.",
                    risk="low",
                    requires_isolation=True,
                    rationale=[f"Row-estimate error exceeded 10x on '{table}' in the latest stored run."],
                    source="plan-diagnostics",
                    metadata={"table": table},
                )
            )

    return candidates


__all__ = ["assign_candidate_ids", "generate_fix_candidates"]
