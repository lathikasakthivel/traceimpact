"""Tests for index candidate generation, coverage, redundancy and predicate extraction."""

from __future__ import annotations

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
