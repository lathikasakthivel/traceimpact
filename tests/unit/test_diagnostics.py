"""Tests for deterministic plan and SQL diagnostics."""

from __future__ import annotations

from traceimpact.adapters.base import RelationStats
from traceimpact.analysis.diagnostics import analyze_plan, analyze_sql, pattern_to_finding
from traceimpact.config import ThresholdsConfig
from traceimpact.models.query import SqlPattern


def codes(findings) -> list[str]:
    return [f.code for f in findings]


def test_clean_index_scan_has_no_findings(plan_factory):
    assert analyze_plan(plan_factory("plan_index_scan.json")) == []


def test_seq_scan_large_table_and_row_estimate(plan_factory):
    findings = analyze_plan(plan_factory("plan_seq_scan.json"))
    assert codes(findings) == ["seq_scan_large_table", "row_estimate_mismatch"]

    scan, estimate = findings
    assert scan.severity == "warning"
    assert scan.relation == "orders"
    assert scan.node_path == ""
    assert scan.evidence["rows"] == 2000
    assert scan.evidence["rows_removed_by_filter"] == 19950
    assert scan.recommendation
    assert estimate.category == "statistics"
    assert estimate.evidence["q_error"] == 40.0
    assert "ANALYZE" in (estimate.recommendation or "")


def test_seq_scan_on_small_table_is_info_only(plan_factory):
    stats = {"orders": RelationStats(table="orders", estimated_rows=50, relation_pages=2)}
    findings = analyze_plan(plan_factory("plan_seq_scan.json"), relation_stats=stats)
    assert "seq_scan_small_table" in codes(findings)
    small = next(f for f in findings if f.code == "seq_scan_small_table")
    assert small.severity == "info"
    assert "seq_scan_large_table" not in codes(findings)


def test_regressed_plan_reports_sort_spill_and_seq_scan(plan_factory):
    findings = analyze_plan(plan_factory("plan_regressed.json"))
    found = codes(findings)
    assert "sort_spills_to_disk" in found
    assert "seq_scan_large_table" in found
    spill = next(f for f in findings if f.code == "sort_spills_to_disk")
    assert spill.evidence["temp_read_blocks"] == 512
    assert spill.evidence["sort_method"] == "external merge"


def test_nested_loop_with_repeated_inner_seq_scan_is_critical(plan_factory):
    findings = analyze_plan(plan_factory("plan_nested_loop.json"))
    loop = next(f for f in findings if f.code == "repeated_seq_scan_in_loop")
    assert loop.severity == "critical"
    assert loop.relation == "order_items"
    assert loop.evidence["loops"] == 500
    assert loop.evidence["total_rows"] == 5000
    assert loop.confidence == 0.95
    assert loop.node_path == "1"
    # The outer scan is small (500 rows); the inner scan is flagged as large.
    assert codes(findings).count("seq_scan_large_table") == 1
    assert codes(findings).count("row_estimate_mismatch") == 2


def test_nested_loop_many_iterations_threshold():
    from traceimpact.models.plan import PlanIR, PlanNode

    plan = PlanIR(
        root=PlanNode(
            node_type="Nested Loop",
            plan_rows=10,
            actual_rows=10,
            actual_loops=5000,
            children=[
                PlanNode(node_type="Seq Scan", relation_name="a", plan_rows=10, actual_rows=10, actual_loops=1),
                PlanNode(node_type="Index Scan", relation_name="b", plan_rows=1, actual_rows=1, actual_loops=5000),
            ],
        )
    )
    plan.assign_paths()
    findings = analyze_plan(plan)
    assert "nested_loop_many_iterations" in codes(findings)
    # Raising the threshold above 5000 suppresses the finding.
    assert "nested_loop_many_iterations" not in codes(
        analyze_plan(plan, thresholds=ThresholdsConfig(nested_loop_loops=10_000))
    )


def test_full_seq_scan_without_filter_is_info(plan_factory):
    findings = analyze_plan(plan_factory("plan_spill.json"))
    full = next(f for f in findings if f.code == "seq_scan_full_table")
    assert full.severity == "info"
    assert full.relation == "order_items"


def test_hash_join_fixture_only_full_scan_info(plan_factory):
    findings = analyze_plan(plan_factory("plan_hash_join.json"))
    assert codes(findings) == ["seq_scan_full_table"]


def test_parallel_plan_has_no_findings(plan_factory):
    assert analyze_plan(plan_factory("plan_parallel.json")) == []


def test_high_buffer_reads_on_non_seq_scan_node():
    from traceimpact.models.plan import PlanIR, PlanNode

    plan = PlanIR(
        root=PlanNode(
            node_type="Bitmap Heap Scan",
            relation_name="orders",
            plan_rows=100,
            actual_rows=100,
            actual_loops=1,
            shared_read_blocks=5000,
            shared_hit_blocks=0,
        )
    )
    plan.assign_paths()
    findings = analyze_plan(plan)
    assert "high_buffer_reads" in codes(findings)
    high = next(f for f in findings if f.code == "high_buffer_reads")
    assert high.severity == "info"
    assert high.evidence["shared_read_blocks"] == 5000


def test_index_scan_with_many_filtered_rows():
    from traceimpact.models.plan import PlanIR, PlanNode

    plan = PlanIR(
        root=PlanNode(
            node_type="Index Scan",
            relation_name="orders",
            index_name="idx_status",
            plan_rows=10,
            actual_rows=10,
            actual_loops=1,
            rows_removed_by_filter=5000,
            filter="(status = 'paid')",
        )
    )
    plan.assign_paths()
    findings = analyze_plan(plan)
    assert "index_scan_many_filtered_rows" in codes(findings)
    finding = next(f for f in findings if f.code == "index_scan_many_filtered_rows")
    assert finding.severity == "info"
    assert finding.index_name == "idx_status"


def test_hash_spill_detected():
    from traceimpact.models.plan import PlanIR, PlanNode

    plan = PlanIR(
        root=PlanNode(
            node_type="Hash",
            plan_rows=1000,
            actual_rows=1000,
            actual_loops=1,
            temp_read_blocks=64,
            temp_written_blocks=64,
        )
    )
    plan.assign_paths()
    findings = analyze_plan(plan)
    assert codes(findings) == ["hash_spills_to_disk"]
    assert findings[0].evidence["temp_read_blocks"] == 64


def test_analyze_plan_includes_sql_patterns(plan_factory):
    sql = "SELECT * FROM orders WHERE name LIKE '%widget%'"
    findings = analyze_plan(plan_factory("plan_index_scan.json"), sql=sql)
    found = codes(findings)
    assert "select_star" in found
    assert "leading_wildcard_like" in found
    for finding in findings:
        if finding.code in {"select_star", "leading_wildcard_like"}:
            assert finding.category == "sql"
            assert finding.confidence == 0.7


def test_analyze_sql_and_pattern_to_finding():
    findings = analyze_sql("SELECT id FROM orders ORDER BY random() LIMIT 5")
    assert "order_by_random" in codes(findings)

    pattern = SqlPattern(
        code="x",
        severity="warning",
        title="t",
        message="m",
        recommendation="fix it",
        evidence={"k": 1},
    )
    finding = pattern_to_finding(pattern)
    assert finding.code == "x"
    assert finding.category == "sql"
    assert finding.recommendation == "fix it"
    assert finding.evidence == {"k": 1}
