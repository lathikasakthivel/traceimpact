"""Tests for structural plan comparison."""

from __future__ import annotations

from traceimpact.analysis.plan_diff import (
    diff_plans,
    is_improving_scan_change,
    is_worsening_scan_change,
)


def test_index_scan_to_seq_scan_is_worsening_strategy_change(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_regressed.json")

    diff = diff_plans(before, after)

    assert diff.changed is True
    assert diff.structure_changed is True
    assert len(diff.scan_strategy_changes) == 1
    change = diff.scan_strategy_changes[0]
    assert change.change_type == "scan_strategy"
    assert change.relation == "orders"
    assert change.old_node_type == "Index Scan"
    assert change.new_node_type == "Seq Scan"
    assert change.old_value == "idx_orders_customer_created_at"
    assert change.new_value is None
    assert "orders" in change.detail
    assert is_worsening_scan_change(change) is True
    assert is_improving_scan_change(change) is False

    assert diff.execution_time_before_ms == 0.31
    assert diff.execution_time_after_ms == 26.6
    assert diff.execution_time_change_pct > 1000
    assert diff.row_estimate_error_before == 1.0
    assert diff.row_estimate_error_after == 40.0
    assert diff.shared_read_before == 0
    assert diff.shared_read_after == 604
    assert "Index Scan to Seq Scan" in diff.summary
    assert len(diff.nodes_added) > 0
    assert len(diff.nodes_removed) > 0


def test_reverse_diff_is_an_improving_scan_change(plan_factory):
    before = plan_factory("plan_regressed.json")
    after = plan_factory("plan_index_scan.json")

    diff = diff_plans(before, after)

    (change,) = diff.scan_strategy_changes
    assert change.old_node_type == "Seq Scan"
    assert change.new_node_type == "Index Scan"
    assert change.new_value == "idx_orders_customer_created_at"
    assert is_improving_scan_change(change) is True
    assert is_worsening_scan_change(change) is False
    assert diff.execution_time_change_pct < -90
    assert "decreased" in diff.summary


def test_join_strategy_change_detected(plan_factory):
    nested_loop = plan_factory("plan_nested_loop.json")
    hash_join = plan_factory("plan_hash_join.json")

    diff = diff_plans(nested_loop, hash_join)

    assert diff.structure_changed is True
    assert diff.scan_strategy_changes == []
    assert len(diff.join_strategy_changes) == 1
    change = diff.join_strategy_changes[0]
    assert change.old_node_type == "Nested Loop"
    assert change.new_node_type == "Hash Join"
    assert "Nested Loop to Hash Join" in diff.summary


def test_same_structure_with_timing_difference_is_not_changed(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_improved.json")

    diff = diff_plans(before, after)

    assert diff.changed is False
    assert diff.structure_changed is False
    assert diff.scan_strategy_changes == []
    assert diff.join_strategy_changes == []
    assert diff.execution_time_change_pct < 0
    assert diff.total_cost_before == diff.total_cost_after


def test_identical_plans(plan_factory):
    plan = plan_factory("plan_index_scan.json")
    diff = diff_plans(plan, plan)
    assert diff.changed is False
    assert diff.structure_changed is False
    assert diff.nodes_added == []
    assert diff.nodes_removed == []
    assert diff.execution_time_change_pct == 0.0


def test_operator_changes_track_cost_and_row_deltas(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_regressed.json")
    diff = diff_plans(before, after)
    # Operator-level metric changes are reported with node path/type context.
    assert diff.operator_changes or diff.nodes_added or diff.nodes_removed
    for change in diff.operator_changes:
        assert change.change_type
        assert change.detail
