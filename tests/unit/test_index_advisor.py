"""Tests for index candidate generation, coverage, redundancy and predicate extraction."""

from __future__ import annotations

import pytest

from traceimpact.analysis.index_advisor import (
    _is_covered,
    _plans_for_query,
    _table_aliases,
    extract_predicates,
    find_redundant_indexes,
    recommend_indexes,
)
from traceimpact.models.index import ExistingIndex
from traceimpact.models.query import Query
from traceimpact.sql.parser import fingerprint_sql, parse_sql


def make_query(qid: str, sql: str) -> Query:
    return Query(id=qid, sql=sql, name=qid, fingerprint=fingerprint_sql(sql))


def by_table(recs):
    result = {}
    for rec in recs:
        result.setdefault(rec.table, []).append(rec)
    return result


class TestCandidateGeneration:
    def test_equality_plus_order_by_produces_composite_only(self):
        query = make_query(
            "order_history",
            "SELECT o.id FROM orders o WHERE o.customer_id = :cid ORDER BY o.created_at DESC LIMIT 20",
        )
        report = recommend_indexes([query], existing_indexes=[])

        (rec,) = report.recommendations
        assert rec.table == "orders"
        assert rec.columns == ["customer_id", "created_at"]
        assert rec.method == "btree"
        assert rec.sql == "CREATE INDEX idx_orders_customer_id_created_at ON orders (customer_id, created_at);"
        assert rec.benefit == "high"
        assert rec.confidence == 0.8
        assert rec.related_queries == ["order_history"]
        assert "equality filter" in rec.reason and "ordering" in rec.reason
        assert rec.tradeoffs
        assert report.notes  # warns that no existing indexes were supplied

    def test_leading_prefix_candidate_is_dropped(self):
        # (status) is a leading prefix of (status, created_at) and must not be recommended twice.
        query = make_query(
            "orders_by_status",
            "SELECT o.id FROM orders o WHERE o.status = :status ORDER BY o.created_at DESC LIMIT 50",
        )
        report = recommend_indexes([query], existing_indexes=[])
        assert [(r.table, r.columns) for r in report.recommendations] == [
            ("orders", ["status", "created_at"])
        ]

    def test_leading_wildcard_like_produces_trigram_gin(self):
        query = make_query("product_search", "SELECT p.id FROM products p WHERE p.name ILIKE '%widget%'")
        report = recommend_indexes([query], existing_indexes=[])

        (rec,) = report.recommendations
        assert rec.table == "products"
        assert rec.columns == ["name"]
        assert rec.method == "gin"
        assert rec.sql == "CREATE INDEX idx_gin_products_name ON products USING gin (name gin_trgm_ops);"
        assert "pg_trgm" in rec.reason
        assert any("pg_trgm" in t for t in rec.tradeoffs)

    def test_prefix_like_produces_btree_range_candidate(self):
        query = make_query("prefix", "SELECT id FROM products WHERE name LIKE 'widget%'")
        report = recommend_indexes([query], existing_indexes=[])
        (rec,) = report.recommendations
        assert rec.method == "btree"
        assert rec.columns == ["name"]
        assert "prefix LIKE" in rec.reason

    def test_aliases_resolve_to_real_tables_and_join_keys(self):
        query = make_query(
            "join",
            "SELECT c.id, o.id FROM customers c JOIN orders o ON o.customer_id = c.id "
            "WHERE c.email = :email AND o.status = :status",
        )
        report = recommend_indexes([query], existing_indexes=[])
        grouped = by_table(report.recommendations)
        assert set(grouped) == {"customers", "orders"}
        assert grouped["customers"][0].columns == ["email"]
        assert any(r.columns == ["status"] or r.columns == ["status", "customer_id"] for r in grouped["orders"])
        all_reasons = " ".join(r.reason for r in report.recommendations)
        assert "join key" in all_reasons
        # No candidate should be attributed to an alias name.
        assert "c" not in grouped and "o" not in grouped

    def test_composite_includes_equality_range_and_order_by_capped_at_three(self):
        query = make_query(
            "combo",
            "SELECT id FROM orders WHERE status = :s AND total > :t AND created_at >= :d "
            "ORDER BY updated_at DESC",
        )
        report = recommend_indexes([query], existing_indexes=[])
        composites = [r for r in report.recommendations if len(r.columns) > 1]
        assert composites
        # Capped at three columns: equality filter first, then range filters.
        assert composites[0].columns == ["status", "created_at", "total"]
        assert "equality filter + range filter" in composites[0].reason

    def test_unfiltered_order_by_gets_low_benefit_ordering_index(self):
        query = make_query("recent", "SELECT id, total FROM orders ORDER BY created_at DESC LIMIT 10")
        report = recommend_indexes([query], existing_indexes=[])
        (rec,) = report.recommendations
        assert rec.columns == ["created_at"]
        assert rec.benefit == "low"
        assert rec.confidence == 0.35
        assert "ORDER BY" in rec.reason

    def test_unfiltered_group_by_gets_grouping_index(self):
        query = make_query("agg", "SELECT status, COUNT(*) FROM orders GROUP BY status")
        report = recommend_indexes([query], existing_indexes=[])
        (rec,) = report.recommendations
        assert rec.columns == ["status"]
        assert "GROUP BY" in rec.reason

    def test_seq_scan_plan_evidence_raises_score_and_benefit(self, plan_factory):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        plan = plan_factory("plan_seq_scan.json")  # Seq Scan on orders, 2000 actual rows
        report = recommend_indexes([query], plans={"q": plan}, existing_indexes=[])
        (rec,) = report.recommendations
        assert rec.benefit == "high"
        assert rec.confidence == 0.8

    def test_unparseable_sql_is_ignored(self):
        report = recommend_indexes([make_query("bad", "SELECT * FROM (")], existing_indexes=[])
        assert report.recommendations == []

    def test_unsafe_identifiers_are_rejected(self):
        query = make_query("weird", 'SELECT id FROM "weird table" WHERE "bad-col" = :x')
        report = recommend_indexes([query], existing_indexes=[])
        assert report.recommendations == []

    def test_empty_query_list(self):
        report = recommend_indexes([], existing_indexes=[])
        assert report.recommendations == []
        assert "No missing index candidates" in " ".join(report.notes)


class TestExistingIndexCoverage:
    def test_btree_prefix_coverage_suppresses_candidates(self):
        queries = [
            make_query("h", "SELECT id FROM orders WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 20"),
            make_query("s", "SELECT id FROM orders WHERE status = :status ORDER BY created_at DESC LIMIT 20"),
            make_query("p", "SELECT id FROM products WHERE name ILIKE '%widget%'"),
        ]
        existing = [
            ExistingIndex(name="idx_orders_customer_created", table="orders", columns=["customer_id", "created_at"]),
            ExistingIndex(name="idx_orders_status_created", table="orders", columns=["status", "created_at"]),
        ]
        report = recommend_indexes(queries, existing_indexes=existing)
        assert [(r.table, r.method) for r in report.recommendations] == [("products", "gin")]

    def test_existing_gin_requires_exact_column_list(self):
        queries = [make_query("p", "SELECT id FROM products WHERE name ILIKE '%widget%'")]
        exact = [ExistingIndex(name="idx_name_trgm", table="products", columns=["name"], method="gin")]
        assert recommend_indexes(queries, existing_indexes=exact).recommendations == []

        other_column = [ExistingIndex(name="idx_other_trgm", table="products", columns=["description"], method="gin")]
        assert len(recommend_indexes(queries, existing_indexes=other_column).recommendations) == 1

    def test_is_covered_rules(self):
        existing = [ExistingIndex(name="i", table="orders", columns=["customer_id", "created_at"])]
        assert _is_covered("orders", ("customer_id",), existing, "btree") is True
        assert _is_covered("ORDERS", ("CUSTOMER_ID", "created_at"), existing, "btree") is True
        assert _is_covered("orders", ("created_at",), existing, "btree") is False
        assert _is_covered("orders", ("customer_id", "created_at", "total"), existing, "btree") is False

        gin = [ExistingIndex(name="g", table="products", columns=["name"], method="gin")]
        assert _is_covered("products", ("name",), gin, "gin") is True
        assert _is_covered("products", ("name",), gin, "btree") is False

        partial = [ExistingIndex(name="p", table="orders", columns=["status"], predicate="status = 'paid'")]
        assert _is_covered("orders", ("status",), partial, "btree") is False


class TestRedundancy:
    def test_prefix_and_duplicate_indexes_are_redundant(self):
        existing = [
            ExistingIndex(name="a_status", table="orders", columns=["status"]),
            ExistingIndex(name="b_status_created", table="orders", columns=["status", "created_at"]),
            ExistingIndex(name="c_dup1", table="orders", columns=["customer_id"]),
            ExistingIndex(name="c_dup2", table="orders", columns=["customer_id"]),
            ExistingIndex(name="g_name", table="products", columns=["name"], method="gin"),
            ExistingIndex(name="g_name2", table="products", columns=["name"], method="gin"),
        ]
        redundant = find_redundant_indexes(existing)
        pairs = {(r.redundant, r.covered_by) for r in redundant}
        assert ("a_status", "b_status_created") in pairs
        assert ("c_dup2", "c_dup1") in pairs
        assert ("g_name2", "g_name") in pairs
        assert len(redundant) == 3
        prefix = next(r for r in redundant if r.redundant == "a_status")
        assert "prefix" in prefix.reason
        dup = next(r for r in redundant if r.redundant == "c_dup2")
        assert "duplicates" in dup.reason

    def test_unique_primary_and_partial_indexes_are_not_reported(self):
        existing = [
            ExistingIndex(name="u_status", table="orders", columns=["status"], is_unique=True),
            ExistingIndex(name="p_status", table="orders", columns=["status"], is_primary=True),
            ExistingIndex(name="partial", table="orders", columns=["status"], predicate="status = 'paid'"),
            ExistingIndex(name="big", table="orders", columns=["status", "created_at"]),
        ]
        redundant = find_redundant_indexes(existing)
        flagged = {r.redundant for r in redundant}
        assert "u_status" not in flagged
        assert "p_status" not in flagged
        assert "partial" not in flagged

    def test_report_includes_redundant_indexes(self):
        existing = [
            ExistingIndex(name="idx_a", table="orders", columns=["status"]),
            ExistingIndex(name="idx_b", table="orders", columns=["status", "created_at"]),
        ]
        report = recommend_indexes([], existing_indexes=existing)
        assert [r.redundant for r in report.redundant_indexes] == ["idx_a"]
        assert report.existing_indexes == existing


class TestPredicateExtraction:
    def test_extracts_operators_and_columns(self):
        sql = (
            "SELECT * FROM orders o WHERE o.status = :s AND o.total > 100 "
            "AND o.created_at BETWEEN :a AND :b AND o.customer_id IN (1, 2) "
            "AND o.note LIKE '%x%' AND o.code LIKE 'ab%'"
        )
        predicates = extract_predicates(sql)
        assert ("o", "status", "eq") in predicates
        assert ("o", "total", "range") in predicates
        assert ("o", "created_at", "range") in predicates
        assert ("o", "customer_id", "in") in predicates
        assert ("o", "note", "like_contains") in predicates
        assert ("o", "code", "like_prefix") in predicates
        assert len(predicates) == len(set(predicates))

    def test_unqualified_columns_and_no_where(self):
        assert extract_predicates("SELECT * FROM orders WHERE status = 'paid'") == [(None, "status", "eq")]
        assert extract_predicates("SELECT * FROM orders") == []
        assert extract_predicates("SELECT * FROM (") == []


class TestHelpers:
    def test_table_aliases(self):
        tree = parse_sql("SELECT o.id FROM orders o JOIN customers AS c ON c.id = o.customer_id")
        assert _table_aliases(tree) == {
            "o": "orders",
            "orders": "orders",
            "c": "customers",
            "customers": "customers",
        }

    def test_plans_for_query_matches_base_and_parameter_variants(self, plan_factory):
        plan = plan_factory("plan_seq_scan.json")
        plans = {"q": plan, "q#1": plan, "q#2": plan, "q_other": plan}
        keys = [k for k, _ in _plans_for_query(plans, "q")]
        assert keys == ["q", "q#1", "q#2"]
        assert _plans_for_query(plans, "missing") == []

class _FakeHypopgAdapter:
    """Minimal adapter double for HypoPG advisor verification paths."""

    def __init__(
        self,
        *,
        status=None,
        pairs=None,
        pair_error=None,
        only_single=False,
    ):
        self.status = status or {
            "name": "hypopg",
            "available": True,
            "installed": True,
            "installed_version": "1.4.6",
            "default_version": "1.4.6",
            "comment": "Hypothetical indexes for PostgreSQL",
        }
        self.pairs = pairs or {}
        self.pair_error = pair_error
        self.only_single = only_single
        self.calls = []
        self.single_calls = []

    def list_indexes(self, table=None):
        return []

    def hypopg_status(self):
        return dict(self.status)

    def has_hypopg(self):
        return bool(self.status.get("installed") or self.status.get("available"))

    def explain_with_hypothetical_pair(self, sql, index_ddl, params=None):
        if self.only_single:
            raise AssertionError("pair method should not be used")
        self.calls.append((sql, index_ddl, params))
        if self.pair_error:
            raise self.pair_error
        before_cost, after_cost = self.pairs.get("costs", (100.0, 25.0))
        after_source = self.pairs.get("after_source", "after")
        return (
            _make_plan(before_cost, source=sql),
            _make_plan(after_cost, source=after_source),
        )

    def explain_with_hypothetical(self, sql, index_ddl, params=None):
        self.single_calls.append((sql, index_ddl, params))
        if self.pair_error:
            raise self.pair_error
        before_cost, after_cost = self.pairs.get("costs", (100.0, 25.0))
        return _make_plan(after_cost, source="after")


def _make_plan(cost: float, *, source=None, rows: float = 1000.0):
    from traceimpact.models.plan import PlanIR, PlanNode

    return PlanIR(
        root=PlanNode(
            node_type="Seq Scan",
            relation_name="orders",
            plan_rows=rows,
            total_cost=cost,
        ),
        source=source,
    )


class TestHypoPGVerification:
    def test_installed_hypopg_verifies_candidates_with_before_after_costs(self):
        query = make_query(
            "q",
            "SELECT id FROM orders WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 10",
        )
        plan = _make_plan(100.0, source=query.sql)
        adapter = _FakeHypopgAdapter(
            pairs={"costs": (200.0, 40.0)},
        )
        report = recommend_indexes(
            [query],
            plans={"q": plan},
            adapter=adapter,
            existing_indexes=[],
            params_by_query={"q": {"cid": 7}},
        )
        assert report.recommendations
        assert adapter.calls
        for rec in report.recommendations:
            assert rec.hypothetical_tested is True
            assert rec.read_cost_before == 200.0
            assert rec.read_cost_after == 40.0
            assert rec.estimated_read_improvement_pct == 80.0
            assert rec.metadata["hypopg_hypothetical_only"] is True
            assert rec.metadata["hypopg_query_id"] == "q"
        # Params are forwarded to the pair checker.
        assert all(call[2] == {"cid": 7} for call in adapter.calls)
        notes = " ".join(report.notes)
        assert "HypoPG 1.4.6 verified" in notes
        assert "no physical indexes were created" in notes
        assert "verified" in notes.lower()

    def test_available_but_not_enabled_does_not_claim_verification(self):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        plan = _make_plan(100.0, source=query.sql)
        adapter = _FakeHypopgAdapter(
            status={
                "name": "hypopg",
                "available": True,
                "installed": False,
                "installed_version": None,
                "default_version": "1.4.6",
            }
        )
        report = recommend_indexes([query], plans={"q": plan}, adapter=adapter, existing_indexes=[])
        assert adapter.calls == []
        assert all(not r.hypothetical_tested for r in report.recommendations)
        notes = " ".join(report.notes)
        assert "available on the server but is not enabled" in notes
        assert "heuristic" in notes
        assert "verified" not in notes.lower()

    def test_missing_hypopg_notes_are_truthful(self):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        adapter = _FakeHypopgAdapter(
            status={
                "name": "hypopg",
                "available": False,
                "installed": False,
                "installed_version": None,
                "default_version": None,
            }
        )
        report = recommend_indexes([query], adapter=adapter, existing_indexes=[])
        notes = " ".join(report.notes)
        assert "not available/installed" in notes
        assert "heuristic" in notes
        assert "verified" not in notes.lower()

    def test_unsupported_gin_candidate_is_not_sent_to_hypopg(self):
        query = make_query("q", "SELECT id FROM products WHERE name ILIKE '%widget%'")
        plan = _make_plan(100.0, source=query.sql)
        adapter = _FakeHypopgAdapter()
        report = recommend_indexes([query], plans={"q": plan}, adapter=adapter, existing_indexes=[])
        assert [r.method for r in report.recommendations] == ["gin"]
        rec = report.recommendations[0]
        assert rec.hypothetical_tested is False
        assert "unsupported access method 'gin'" in rec.metadata["hypopg_skipped_reason"]
        assert adapter.calls == []
        notes = " ".join(report.notes)
        assert "skipped for 1 candidate" in notes
        assert "verified" not in notes.lower()

    def test_hypopg_failure_falls_back_to_heuristics_with_error_note(self):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        plan = _make_plan(100.0, source=query.sql)
        adapter = _FakeHypopgAdapter(pair_error=RuntimeError("hypopg_create_index failed"))
        report = recommend_indexes([query], plans={"q": plan}, adapter=adapter, existing_indexes=[])
        assert report.recommendations
        for rec in report.recommendations:
            assert rec.hypothetical_tested is False
            assert "hypopg_create_index failed" in rec.metadata["hypopg_error"]
        notes = " ".join(report.notes)
        assert "verification failed" in notes
        assert "heuristic estimates were kept" in notes
        assert "verified" not in notes.lower()

    def test_multiple_queries_candidates_and_repeated_recommendations(self):
        q1 = make_query("q1", "SELECT id FROM orders WHERE customer_id = :cid")
        q2 = make_query("q2", "SELECT id FROM orders WHERE status = :status AND total > :total")
        plans = {
            "q1": _make_plan(50.0, source=q1.sql),
            "q2": _make_plan(80.0, source=q2.sql),
        }
        adapter = _FakeHypopgAdapter(pairs={"costs": (100.0, 50.0)})
        first = recommend_indexes(
            [q1, q2],
            plans=plans,
            adapter=adapter,
            existing_indexes=[],
            params_by_query={"q1": {"cid": 1}, "q2": {"status": "paid", "total": 10}},
        )
        second = recommend_indexes(
            [q1, q2],
            plans=plans,
            adapter=adapter,
            existing_indexes=[],
            params_by_query={"q1": {"cid": 1}, "q2": {"status": "paid", "total": 10}},
        )
        assert len(first.recommendations) >= 2
        assert all(r.hypothetical_tested for r in first.recommendations)
        assert [r.sql for r in first.recommendations] == [r.sql for r in second.recommendations]
        # Each recommendation is checked at least once, and repeated runs stay stable.
        assert len(adapter.calls) >= len(first.recommendations)
        assert len(second.recommendations) == len(first.recommendations)

    def test_partial_and_expression_candidates_are_generated_and_verified(self):
        partial_query = make_query(
            "partial",
            "SELECT id FROM orders WHERE status = 'paid' ORDER BY created_at DESC LIMIT 20",
        )
        expr_query = make_query("expr", "SELECT id FROM orders WHERE lower(email) = :email")
        plans = {
            "partial": _make_plan(100.0, source=partial_query.sql),
            "expr": _make_plan(100.0, source=expr_query.sql),
        }
        adapter = _FakeHypopgAdapter(pairs={"costs": (100.0, 20.0)})
        report = recommend_indexes(
            [partial_query, expr_query],
            plans=plans,
            adapter=adapter,
            existing_indexes=[],
        )
        partials = [r for r in report.recommendations if r.predicate]
        expressions = [r for r in report.recommendations if r.expressions]
        assert partials, [r.sql for r in report.recommendations]
        assert any("WHERE status = 'paid'" in r.sql for r in partials)
        assert all(r.hypothetical_tested for r in partials)
        assert expressions, [r.sql for r in report.recommendations]
        assert any("lower(email)" in r.sql for r in expressions)
        assert all(r.hypothetical_tested for r in expressions)
        checked_ddls = [ddl for _, ddl, _ in adapter.calls]
        assert any("WHERE status = 'paid'" in sql for sql in checked_ddls)
        assert any("lower(email)" in sql for sql in checked_ddls)

    def test_single_plan_fallback_adapter_still_uses_fresh_captured_cost(self):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        plan = _make_plan(150.0, source=query.sql)
        adapter = _FakeHypopgAdapter(only_single=True)
        adapter.explain_with_hypothetical_pair = None  # type: ignore[assignment]
        report = recommend_indexes([query], plans={"q": plan}, adapter=adapter, existing_indexes=[])
        assert report.recommendations
        assert adapter.single_calls
        for rec in report.recommendations:
            assert rec.hypothetical_tested is True
            assert rec.read_cost_before == 150.0
            assert rec.read_cost_after == 25.0
            assert rec.estimated_read_improvement_pct == pytest.approx(83.33, abs=0.01)

    def test_none_parameters_are_omitted_when_calling_hypopg(self):
        query = make_query("q", "SELECT id FROM orders WHERE customer_id = :cid")
        plan = _make_plan(100.0, source=query.sql)
        adapter = _FakeHypopgAdapter()
        recommend_indexes(
            [query],
            plans={"q": plan},
            adapter=adapter,
            existing_indexes=[],
            params_by_query={"q": {"cid": 5, "unused": None}},
        )
        assert adapter.calls
        assert all(call[2] == {"cid": 5} for call in adapter.calls)
