"""Tests for the PostgreSQL EXPLAIN JSON -> PlanIR normaliser and PlanIR helpers."""

from __future__ import annotations

import pytest

from traceimpact.adapters.postgres.plan_parser import parse_explain_json
from traceimpact.errors import PlanParseError
from traceimpact.models.plan import PlanIR, PlanNode


def test_seq_scan_fixture(plan_factory):
    plan = plan_factory("plan_seq_scan.json")
    assert isinstance(plan.root, PlanNode)
    assert plan.root.node_type == "Seq Scan"
    assert plan.root.relation_name == "orders"
    assert plan.execution_time_ms == 5.85
    assert plan.planning_time_ms == 0.12
    assert plan.node_count() == 1
    assert plan.max_depth() == 1
    assert plan.root.path == ""
    assert plan.root.total_actual_rows == 2000
    assert plan.root.rows_removed_by_filter == 19950
    assert plan.root.buffer_reads == 180
    assert plan.root.buffer_hits == 5
    assert plan.root.row_estimate_error == pytest.approx(40.0)
    assert plan.root.has_actuals is True
    assert plan.root.is_seq_scan is True
    assert plan.total_rows_returned() == 2000
    assert plan.max_row_estimate_error() == pytest.approx(40.0)


def test_nested_structure_paths_and_walk(plan_factory):
    plan = plan_factory("plan_nested_loop.json")
    types = [n.node_type for n in plan.walk()]
    assert types == ["Nested Loop", "Seq Scan", "Seq Scan"]
    paths = [n.path for n in plan.walk()]
    assert paths == ["", "0", "1"]
    assert [n.path for n in plan.scan_nodes()] == ["0", "1"]
    assert plan.max_depth() == 2
    assert plan.node_count() == 3
    assert plan.root.join_type == "Inner"
    inner = plan.root.children[1]
    assert inner.relation_name == "order_items"
    assert inner.actual_loops == 500
    assert inner.total_actual_rows == 5000


def test_find_nodes_and_display_name(plan_factory):
    plan = plan_factory("plan_regressed.json")
    assert len(plan.find_nodes("Sort")) == 1
    assert len(plan.find_nodes("Limit", "Seq Scan")) == 2
    assert plan.find_nodes("Hash Join") == []
    seq = plan.find_nodes("Seq Scan")[0]
    assert "Seq Scan" in seq.display_name()
    assert "orders" in seq.display_name()


def test_buffer_totals(plan_factory):
    plan = plan_factory("plan_regressed.json")
    totals = plan.buffer_totals()
    assert totals["shared_read"] == 604
    assert totals["shared_hit"] == 32
    assert totals["temp_read"] == 512
    assert totals["temp_written"] == 512


def test_spill_fixture_temp_blocks(plan_factory):
    plan = plan_factory("plan_spill.json")
    sort = plan.root
    assert sort.is_sort is True
    assert sort.temp_blocks == 2560
    assert sort.sort_method == "external merge"
    assert sort.sort_key == ["oi.quantity DESC"]
    assert sort.extra.get("Sort Space Type") == "Disk"


def test_parallel_fixture_preserves_extra_fields(plan_factory):
    plan = plan_factory("plan_parallel.json")
    gather = plan.root
    assert gather.node_type == "Gather"
    assert gather.extra.get("Workers Planned") == 2
    assert gather.extra.get("Workers Launched") == 2
    child = gather.children[0]
    assert child.node_type == "Parallel Seq Scan"
    assert child.actual_loops == 3


def test_hash_join_fixture(plan_factory):
    plan = plan_factory("plan_hash_join.json")
    assert plan.root.node_type == "Hash Join"
    assert plan.root.is_join is True
    assert plan.root.hash_cond == "(oi.order_id = o.id)"
    assert [n.node_type for n in plan.walk()] == ["Hash Join", "Seq Scan", "Hash", "Seq Scan"]
    assert plan.root.children[1].is_hash is True


def test_structure_signature_and_fingerprint(plan_factory):
    index_scan = plan_factory("plan_index_scan.json")
    improved = plan_factory("plan_improved.json")
    regressed = plan_factory("plan_regressed.json")

    # Same operators/relations -> identical structure and fingerprint despite
    # different timings, buffer counts and index scan direction.
    assert index_scan.structure_signature() == improved.structure_signature()
    assert index_scan.plan_fingerprint() == improved.plan_fingerprint()
    assert len(index_scan.plan_fingerprint()) == 16

    # Different plan shape -> different fingerprint.
    assert regressed.plan_fingerprint() != index_scan.plan_fingerprint()
    assert regressed.structure_signature() != index_scan.structure_signature()


def test_index_scan_fields(plan_factory):
    plan = plan_factory("plan_index_scan.json")
    scan = plan.find_nodes("Index Scan")[0]
    assert scan.index_name == "idx_orders_customer_created_at"
    assert scan.index_cond == "(o.customer_id = 250)"
    assert scan.scan_direction == "Backward"
    assert scan.is_index_scan is True
    assert scan.buffer_reads == 0
    assert scan.buffer_hits == 44


def test_to_dict_from_dict_roundtrip(plan_factory):
    plan = plan_factory("plan_hash_join.json")
    data = plan.to_dict()
    restored = PlanIR.from_dict(data)
    assert restored.plan_fingerprint() == plan.plan_fingerprint()
    assert restored.execution_time_ms == plan.execution_time_ms
    assert [n.node_type for n in restored.walk()] == [n.node_type for n in plan.walk()]
    assert restored.root.children[1].children[0].relation_name == "order_items"


def test_parse_accepts_json_string_and_sets_metadata():
    raw = '[{"Plan": {"Node Type": "Result", "Plan Rows": 1, "Total Cost": 0.01}, "Execution Time": 0.01}]'
    plan = parse_explain_json(raw, pg_version="16.4", source="SELECT 1;", schema_version="v1")
    assert plan.root.node_type == "Result"
    assert plan.pg_version == "16.4"
    assert plan.source == "SELECT 1;"
    assert plan.schema_version == "v1"
    assert plan.execution_time_ms == 0.01
    # The raw payload is intentionally not retained to keep stored plans small.
    assert plan.raw is None


def test_parse_without_actuals(plan_factory):
    raw = '[{"Plan": {"Node Type": "Seq Scan", "Relation Name": "t", "Plan Rows": 100, "Total Cost": 5.0}}]'
    plan = parse_explain_json(raw)
    node = plan.root
    assert node.has_actuals is False
    assert node.actual_rows is None
    assert node.row_estimate_error is None
    assert plan.execution_time_ms is None
    assert node.buffer_reads == 0


def test_parse_old_buffer_field_names():
    raw = (
        '[{"Plan": {"Node Type": "Seq Scan", "Relation Name": "t", "Plan Rows": 10, '
        '"Actual Rows": 10, "Actual Loops": 1, "Shared Hit Blocks": 3, "Shared Read Blocks": 4, '
        '"Local Hit Blocks": 1, "Temp Read Blocks": 2}}]'
    )
    plan = parse_explain_json(raw)
    node = plan.root
    assert node.shared_hit_blocks == 3
    assert node.shared_read_blocks == 4
    assert node.local_hit_blocks == 1
    assert node.temp_read_blocks == 2


def test_invalid_plan_raises_plan_parse_error():
    with pytest.raises(PlanParseError):
        parse_explain_json("not json at all")
    with pytest.raises(PlanParseError):
        parse_explain_json([])
    with pytest.raises(PlanParseError):
        parse_explain_json([{"no_plan": True}])
    with pytest.raises(PlanParseError):
        parse_explain_json({"Plan": "wrong type"})


def test_node_helpers_on_empty_node():
    node = PlanNode(node_type="Result")
    assert node.has_actuals is False
    assert node.loops == 1.0
    assert node.total_actual_rows == 0
    assert node.buffer_reads == 0
    assert node.buffer_hits == 0
    assert node.temp_blocks == 0
    assert node.self_time_ms is None
    assert list(node.walk()) == [node]


def test_self_time_excludes_children(plan_factory):
    plan = plan_factory("plan_nested_loop.json")
    root = plan.root
    assert root.actual_total_time == 22.4
    # Children run once (2.1 ms) and 500 times (0.03 ms per loop = 15 ms).
    assert root.self_time_ms == pytest.approx(22.4 - 2.1 - 0.03 * 500)
    leaf = root.children[0]
    assert leaf.self_time_ms == pytest.approx(2.1)
    inner = root.children[1]
    assert inner.self_time_ms == pytest.approx(0.03 * 500)
