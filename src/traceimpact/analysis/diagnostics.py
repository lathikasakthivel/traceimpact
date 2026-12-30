"""Execution-plan and SQL diagnostics.

Rules are deterministic and evidence-based. Each finding carries the evidence
that triggered it so developers can verify the conclusion instead of trusting
a black box.
"""

from __future__ import annotations

from typing import Optional

from traceimpact.adapters.base import RelationStats
from traceimpact.config import ThresholdsConfig
from traceimpact.models.diagnostics import DiagnosticFinding
from traceimpact.models.plan import PlanIR, PlanNode
from traceimpact.models.query import SqlPattern
from traceimpact.sql.patterns import analyze_sql_patterns


def analyze_plan(
    plan: PlanIR,
    *,
    sql: Optional[str] = None,
    relation_stats: Optional[dict[str, RelationStats]] = None,
    thresholds: Optional[ThresholdsConfig] = None,
) -> list[DiagnosticFinding]:
    """Analyse a plan and return diagnostic findings."""
    t = thresholds or ThresholdsConfig()
    stats = relation_stats or {}
    findings: list[DiagnosticFinding] = []

    for node in plan.walk():
        findings.extend(_check_seq_scan(node, stats, t))
        findings.extend(_check_row_estimate(node, t))
        findings.extend(_check_nested_loop(node, t))
        findings.extend(_check_sort_spill(node, t))
        findings.extend(_check_hash_spill(node, t))
        findings.extend(_check_index_filter(node))
        findings.extend(_check_high_buffer_reads(node, t))

    # Repeated sequential scan inside nested loops (very common N+1-ish plan shape).
    for join in plan.walk():
        if join.node_type != "Nested Loop" or not join.children:
            continue
        inner = join.children[-1]
        for node in inner.walk():
            if node.is_seq_scan and node.loops > 1:
                findings.append(
                    DiagnosticFinding(
                        code="repeated_seq_scan_in_loop",
                        severity="critical",
                        category="plan",
                        title="Sequential scan repeated inside a nested loop",
                        message=(
                            f"The inner side of a Nested Loop performs a sequential scan on "
                            f"'{node.relation_name or 'a relation'}' {node.loops:,.0f} times. This is "
                            "the classic signature of a missing join index."
                        ),
                        node_path=node.path,
                        relation=node.relation_name,
                        evidence={
                            "loops": node.loops,
                            "rows_per_loop": node.actual_rows,
                            "total_rows": node.total_actual_rows,
                            "buffer_reads": node.buffer_reads,
                        },
                        recommendation=(
                            "Add an index on the join key of the inner relation so each iteration "
                            "becomes an index lookup."
                        ),
                        confidence=0.95,
                    )
                )

    if sql:
        findings.extend(analyze_sql(sql, thresholds=t))
    return findings


def analyze_sql(sql: str, *, thresholds: Optional[ThresholdsConfig] = None) -> list[DiagnosticFinding]:
    """Run static SQL anti-pattern checks and convert them to diagnostic findings."""
    findings: list[DiagnosticFinding] = []
    for pattern in analyze_sql_patterns(sql):
        findings.append(pattern_to_finding(pattern))
    return findings


def pattern_to_finding(pattern: SqlPattern) -> DiagnosticFinding:
    severity = pattern.severity
    return DiagnosticFinding(
        code=pattern.code,
        severity=severity,
        category="sql",
        title=pattern.title,
        message=pattern.message,
        evidence=pattern.evidence,
        recommendation=pattern.recommendation,
        confidence=0.7,
    )


# ---------------------------------------------------------------------------
# Individual rules
# ---------------------------------------------------------------------------


def _check_seq_scan(
    node: PlanNode,
    stats: dict[str, RelationStats],
    t: ThresholdsConfig,
) -> list[DiagnosticFinding]:
    if not node.is_seq_scan:
        return []
    findings: list[DiagnosticFinding] = []
    rows = node.total_actual_rows if node.has_actuals else node.plan_rows
    rows_removed = float(node.rows_removed_by_filter or 0.0)
    relation = node.relation_name or "unknown"
    rel = stats.get(relation) if relation else None

    evidence = {
        "relation": relation,
        "rows": rows,
        "rows_removed_by_filter": rows_removed,
        "buffer_reads": node.buffer_reads,
        "filter": node.filter,
        "estimated_rows": node.plan_rows,
        "relation_estimated_rows": rel.estimated_rows if rel else None,
        "relation_pages": rel.relation_pages if rel else None,
    }

    # Small table: a sequential scan is almost always optimal.
    if rel is not None and 0 < rel.estimated_rows < t.max_seq_scan_rows:
        findings.append(
            DiagnosticFinding(
                code="seq_scan_small_table",
                severity="info",
                category="plan",
                title="Sequential scan on a small table",
                message=(
                    f"Sequential scan on '{relation}' reads ~{rel.estimated_rows:,.0f} rows; "
                    "for a table this small a sequential scan is usually cheaper than an index scan."
                ),
                node_path=node.path,
                relation=relation,
                evidence=evidence,
                confidence=0.9,
            )
        )
        return findings

    if rows < t.max_seq_scan_rows and node.buffer_reads < t.buffer_reads_warning:
        return findings

    # Filter rejects most rows -> an index could help a lot.
    if rows_removed > 0 and rows_removed >= max(rows, 1.0) * 2:
        findings.append(
            DiagnosticFinding(
                code="seq_scan_large_table",
                severity="warning",
                category="plan",
                title="Sequential scan filters out most rows",
                message=(
                    f"Sequential scan on '{relation}' scans {rows + rows_removed:,.0f} rows and "
                    f"returns {rows:,.0f} after discarding {rows_removed:,.0f}. A selective index on "
                    "the filter columns could avoid most of the work."
                ),
                node_path=node.path,
                relation=relation,
                evidence=evidence,
                recommendation="Consider an index on the filter columns (see 'traceimpact index recommend').",
                confidence=0.85,
            )
        )
    elif rows_removed == 0 and not node.filter:
        # Full scan without filter (e.g. aggregate over the whole table).
        findings.append(
            DiagnosticFinding(
                code="seq_scan_full_table",
                severity="info",
                category="plan",
                title="Full sequential scan (no filter)",
                message=(
                    f"Sequential scan reads the whole '{relation}' relation (~{rows:,.0f} rows). "
                    "This can be optimal for aggregates over most of the table, but is expensive if "
                    "the query returns only a few rows."
                ),
                node_path=node.path,
                relation=relation,
                evidence=evidence,
                confidence=0.7,
            )
        )
    else:
        findings.append(
            DiagnosticFinding(
                code="seq_scan_large_table",
                severity="warning",
                category="plan",
                title="Sequential scan on a large table",
                message=(
                    f"Sequential scan on '{relation}' processed {rows:,.0f} rows "
                    f"({node.buffer_reads:,} buffer reads). Verify whether an index can reduce the work."
                ),
                node_path=node.path,
                relation=relation,
                evidence=evidence,
                recommendation="Check whether a selective index on the filter/join columns is beneficial.",
                confidence=0.7,
            )
        )
    return findings


def _check_row_estimate(node: PlanNode, t: ThresholdsConfig) -> list[DiagnosticFinding]:
    if not node.has_actuals:
        return []
    q_error = node.row_estimate_error
    if q_error is None or q_error < t.row_estimate_error:
        return []
    return [
        DiagnosticFinding(
            code="row_estimate_mismatch",
            severity="warning",
            category="statistics",
            title="Planner row estimate is off by a large factor",
            message=(
                f"{node.display_name()}: estimated {node.plan_rows:,.0f} rows but the executor "
                f"observed {node.actual_rows:,.0f} per loop (q-error {q_error:.1f}x). Bad cardinality "
                "estimates lead to poor join and scan choices."
            ),
            node_path=node.path,
            relation=node.relation_name,
            evidence={
                "estimated_rows": node.plan_rows,
                "actual_rows": node.actual_rows,
                "actual_loops": node.actual_loops,
                "q_error": round(q_error, 2),
            },
            recommendation=(
                "Run ANALYZE on the relation, check for correlated columns, or increase the "
                "statistics target for the filtered columns."
            ),
            confidence=0.8,
        )
    ]


def _check_nested_loop(node: PlanNode, t: ThresholdsConfig) -> list[DiagnosticFinding]:
    if node.node_type != "Nested Loop":
        return []
    if node.loops < t.nested_loop_loops:
        return []
    return [
        DiagnosticFinding(
            code="nested_loop_many_iterations",
            severity="warning",
            category="plan",
            title="Nested Loop executes a very large number of iterations",
            message=(
                f"Nested Loop executed {node.loops:,.0f} times. Nested loops are efficient only "
                "when the inner side is indexed and the outer side is small."
            ),
            node_path=node.path,
            evidence={"loops": node.loops, "actual_rows": node.actual_rows},
            recommendation="Check that the inner relation has an index on the join key, or compare with a hash join.",
            confidence=0.75,
        )
    ]


def _check_sort_spill(node: PlanNode, t: ThresholdsConfig) -> list[DiagnosticFinding]:
    if not node.is_sort or node.temp_blocks < t.sort_spill_blocks:
        return []
    return [
        DiagnosticFinding(
            code="sort_spills_to_disk",
            severity="warning",
            category="plan",
            title="Sort operation spills to disk",
            message=(
                f"{node.node_type} wrote {node.temp_blocks:,} temporary blocks to disk. Increasing "
                "work_mem for the session or indexing the sort key can keep the sort in memory."
            ),
            node_path=node.path,
            evidence={
                "temp_read_blocks": node.temp_read_blocks,
                "temp_written_blocks": node.temp_written_blocks,
                "sort_key": node.sort_key,
                "sort_method": node.sort_method,
            },
            recommendation="Consider an index matching the ORDER BY/GROUP BY key or raise work_mem.",
            confidence=0.85,
        )
    ]


def _check_hash_spill(node: PlanNode, t: ThresholdsConfig) -> list[DiagnosticFinding]:
    if node.node_type not in {"Hash", "Hash Join", "HashAggregate"} or node.temp_blocks < t.sort_spill_blocks:
        return []
    return [
        DiagnosticFinding(
            code="hash_spills_to_disk",
            severity="warning",
            category="plan",
            title="Hash operation spills to disk",
            message=(
                f"{node.node_type} spilled {node.temp_blocks:,} temporary blocks to disk. The hash "
                "table did not fit in work_mem."
            ),
            node_path=node.path,
            evidence={
                "temp_read_blocks": node.temp_read_blocks,
                "temp_written_blocks": node.temp_written_blocks,
            },
            recommendation="Increase work_mem for the session, or reduce the input size with an index/selective filter.",
            confidence=0.8,
        )
    ]


def _check_index_filter(node: PlanNode) -> list[DiagnosticFinding]:
    if node.node_type not in {"Index Scan", "Bitmap Heap Scan", "Index Only Scan"}:
        return []
    removed = float(node.rows_removed_by_filter or 0.0)
    rows = node.total_actual_rows
    if removed >= 1000 and removed > max(rows, 1.0) * 5:
        return [
            DiagnosticFinding(
                code="index_scan_many_filtered_rows",
                severity="info",
                category="plan",
                title="Index scan discards many rows",
                message=(
                    f"{node.node_type} on '{node.relation_name}' returned {rows:,.0f} rows but "
                    f"discarded {removed:,.0f} after rechecking the filter. A composite index that "
                    "covers the filter columns can avoid those heap lookups."
                ),
                node_path=node.path,
                relation=node.relation_name,
                index_name=node.index_name,
                evidence={"rows_returned": rows, "rows_removed_by_filter": removed, "filter": node.filter},
                recommendation="Consider a composite or covering index matching the filter predicate.",
                confidence=0.7,
            )
        ]
    return []


def _check_high_buffer_reads(node: PlanNode, t: ThresholdsConfig) -> list[DiagnosticFinding]:
    if node.shared_read_blocks is None or node.shared_read_blocks < t.buffer_reads_warning:
        return []
    # Avoid duplicating the seq-scan finding for the same node.
    if node.is_seq_scan:
        return []
    return [
        DiagnosticFinding(
            code="high_buffer_reads",
            severity="info",
            category="plan",
            title="Operator reads a large number of blocks from disk",
            message=(
                f"{node.display_name()} read {node.shared_read_blocks:,} shared blocks from disk "
                "(cache misses)."
            ),
            node_path=node.path,
            relation=node.relation_name,
            index_name=node.index_name,
            evidence={"shared_read_blocks": node.shared_read_blocks},
            confidence=0.7,
        )
    ]
