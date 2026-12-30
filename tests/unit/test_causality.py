"""Tests for layered performance causality (plan, operator, statistical, code)."""

from __future__ import annotations

from traceimpact.analysis.causality import attribute_operators, diagnose_regression
from traceimpact.analysis.plan_diff import diff_plans


def test_scan_strategy_regression_is_diagnosed_with_high_confidence(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_regressed.json")

    diagnosis = diagnose_regression(
        before,
        after,
        latency_change_pct=300.0,
        buffer_read_before=0,
        buffer_read_after=604,
    )

    assert diagnosis.root_cause == "scan_strategy_change"
    assert diagnosis.confidence == "high"
    assert diagnosis.summary.startswith("Latency regressed 300.0%.")
    assert "less efficient plan" in diagnosis.summary
    evidence = " ".join(diagnosis.evidence)
    assert "Index Scan to Seq Scan" in evidence
    assert "idx_orders_customer_created_at" in evidence
    assert "buffer reads increased" in evidence
    assert "row-estimate error increased" in evidence
    assert any("index still exists" in s for s in diagnosis.suggestions)
    assert any("ANALYZE" in s for s in diagnosis.suggestions)
    assert diagnosis.factors["scan_strategy_changes"]
    assert diagnosis.affected_operators


def test_join_strategy_change_is_attributed(plan_factory):
    nested_loop = plan_factory("plan_nested_loop.json")
    hash_join = plan_factory("plan_hash_join.json")

    diagnosis = diagnose_regression(nested_loop, hash_join, latency_change_pct=-55.9)

    assert diagnosis.root_cause == "join_strategy_change"
    assert diagnosis.confidence == "medium"
    assert "Nested Loop to Hash Join" in " ".join(diagnosis.evidence)
    assert diagnosis.factors["join_strategy_changes"]


def test_latency_only_fallback():
    diagnosis = diagnose_regression(None, None, latency_change_pct=50.0)
    assert diagnosis.root_cause == "latency_only"
    assert diagnosis.confidence == "low"
    assert "without a plan structure change" in diagnosis.summary
    assert diagnosis.suggestions


def test_buffer_increase_without_plan_information():
    diagnosis = diagnose_regression(
        None, None, latency_change_pct=5.0, buffer_read_before=10, buffer_read_after=100
    )
    assert diagnosis.root_cause == "buffer_increase"
    assert diagnosis.confidence == "medium"
    assert "10 to 100" in " ".join(diagnosis.evidence)


def test_code_attribution_takes_precedence_over_plan():
    diagnosis = diagnose_regression(None, None, code_match="app.py:42")
    assert diagnosis.root_cause == "code_change"
    assert diagnosis.confidence == "medium"
    assert diagnosis.factors["code_match"] == "app.py:42"


def test_changed_files_are_recorded_as_factors():
    diagnosis = diagnose_regression(
        None, None, changed_files=["app.py", "migrations/002.sql"], p_value=0.01
    )
    assert diagnosis.factors["changed_files"] == ["app.py", "migrations/002.sql"]
    assert diagnosis.factors["p_value"] == 0.01


def test_unknown_when_no_signal():
    diagnosis = diagnose_regression(None, None)
    assert diagnosis.root_cause == "unknown"
    assert diagnosis.confidence == "low"
    assert "could not be determined" in diagnosis.summary


def test_precomputed_plan_diff_is_reused(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_regressed.json")
    precomputed = diff_plans(before, after)
    diagnosis = diagnose_regression(before, after, plan_diff=precomputed)
    assert diagnosis.root_cause == "scan_strategy_change"


def test_attribute_operators_ranks_positive_buffer_deltas(plan_factory):
    before = plan_factory("plan_index_scan.json")
    after = plan_factory("plan_regressed.json")

    operators = attribute_operators(before, after)

    # Operators are matched by (node type, relation): the Index Scan and the
    # Seq Scan are different operators, so only the Limit node is comparable.
    assert len(operators) == 1
    assert all(op.metric == "buffers" for op in operators)
    top = operators[0]
    assert top.node_type == "Limit"
    assert top.relation is None
    assert top.before == 0.0
    assert top.after == 302.0
    assert top.change_pct is None  # 0 -> 302 has no finite percentage
    assert top.contribution_pct == 100.0
    assert "from zero" in top.detail


def test_attribute_operators_ranks_matching_operators_by_delta():
    from traceimpact.models.plan import PlanIR, PlanNode

    before = PlanIR(
        root=PlanNode(
            node_type="Hash Join",
            children=[
                PlanNode(node_type="Seq Scan", relation_name="orders", shared_read_blocks=100, actual_total_time=2.0, actual_rows=10, actual_loops=1),
                PlanNode(node_type="Seq Scan", relation_name="customers", shared_read_blocks=40, actual_total_time=1.0, actual_rows=10, actual_loops=1),
            ],
        )
    )
    after = PlanIR(
        root=PlanNode(
            node_type="Hash Join",
            children=[
                PlanNode(node_type="Seq Scan", relation_name="orders", shared_read_blocks=250, actual_total_time=2.0, actual_rows=10, actual_loops=1),
                PlanNode(node_type="Seq Scan", relation_name="customers", shared_read_blocks=90, actual_total_time=1.0, actual_rows=10, actual_loops=1),
            ],
        )
    )

    operators = attribute_operators(before, after)

    assert [op.relation for op in operators] == ["orders", "customers"]
    top, second = operators
    assert (top.before, top.after) == (100.0, 250.0)
    assert top.change_pct == 150.0
    assert top.contribution_pct == 75.0
    assert (second.before, second.after) == (40.0, 90.0)
    assert second.change_pct == 125.0
    assert second.contribution_pct == 25.0
    assert "buffer reads 100 → 250" in top.detail


def test_attribute_operators_empty_for_identical_plans(plan_factory):
    plan = plan_factory("plan_index_scan.json")
    assert attribute_operators(plan, plan) == []
