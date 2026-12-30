"""Tests for the schema dependency graph and migration change parsing."""

from __future__ import annotations

from traceimpact.sql.dependencies import (
    DependencyGraph,
    SchemaChange,
    extract_dependencies,
    parse_schema_changes,
)


def test_extract_dependencies_resolves_aliases():
    sql = (
        "SELECT c.id, o.total FROM customers c "
        "JOIN orders o ON o.customer_id = c.id "
        "WHERE c.region = 'EU' AND o.status = 'paid' "
        "ORDER BY o.created_at DESC"
    )
    deps = extract_dependencies("q1", sql)

    assert deps.query_id == "q1"
    assert deps.tables == {"customers", "orders"}
    assert "customers.id" in deps.columns
    assert "orders.total" in deps.columns
    assert "orders.customer_id" in deps.columns
    assert "orders.created_at" in deps.columns
    assert deps.filters == {"customers.region", "orders.status"}
    assert deps.joins == {"orders.customer_id", "customers.id"}
    assert deps.order_by == {"orders.created_at"}


def test_extract_dependencies_group_by_and_unqualified_columns():
    deps = extract_dependencies("agg", "SELECT status, COUNT(*) FROM orders WHERE status = 'paid' GROUP BY status")
    assert deps.tables == {"orders"}
    assert deps.filters == {"orders.status"}
    assert deps.group_by == {"orders.status"}
    # Unqualified select-list columns cannot be attributed to a table.
    assert deps.columns == {"orders.status"}


def test_extract_dependencies_unparseable_sql():
    deps = extract_dependencies("bad", "SELECT * FROM (")
    assert deps.tables == set()
    assert deps.columns == set()


def test_dependency_graph_queries_for_table_and_to_dict():
    graph = DependencyGraph()
    graph.add_queries(
        [
            ("q1", "SELECT o.id FROM orders o WHERE o.customer_id = 1"),
            ("q2", "SELECT c.email FROM customers c WHERE c.id = 1"),
            ("q3", "SELECT o.id, c.email FROM orders o JOIN customers c ON c.id = o.customer_id"),
        ]
    )
    assert graph.queries_for_table("orders") == {"q1", "q3"}
    assert graph.queries_for_table("ORDERS") == {"q1", "q3"}
    assert graph.queries_for_table("missing") == set()

    data = graph.to_dict()
    assert data["queries"]["q1"]["tables"] == ["orders"]
    assert data["table_queries"]["orders"] == ["q1", "q3"]
    assert data["table_queries"]["customers"] == ["q2", "q3"]
    assert "orders.customer_id" in data["column_queries"]
    assert data["column_queries"]["orders.customer_id"] == ["q1", "q3"]


def test_affected_queries_by_table_and_column():
    graph = DependencyGraph()
    graph.add_queries(
        [
            ("q_orders", "SELECT o.id FROM orders o WHERE o.customer_id = 1"),
            ("q_customers", "SELECT c.id FROM customers c WHERE c.email = 'a@b.c'"),
        ]
    )
    by_table = graph.affected_queries([SchemaChange(operation="drop_table", table="orders")])
    assert by_table == {"q_orders"}

    by_column = graph.affected_queries(
        [SchemaChange(operation="alter_table", table="customers", columns={"email"})]
    )
    assert by_column == {"q_customers"}

    # Column not referenced anywhere falls back to the whole table.
    fallback = graph.affected_queries(
        [SchemaChange(operation="alter_table", table="customers", columns={"unused_col"})]
    )
    assert fallback == {"q_customers"}

    # Changes without a table affect nothing.
    assert graph.affected_queries([SchemaChange(operation="drop_index", index="idx_x")]) == set()


def test_parse_schema_changes_for_create_table_index_and_alter():
    sql = """
    CREATE TABLE orders (
        id BIGSERIAL PRIMARY KEY,
        customer_id BIGINT NOT NULL,
        status TEXT NOT NULL,
        total NUMERIC(12, 2) NOT NULL
    );
    CREATE INDEX idx_orders_customer ON orders (customer_id, created_at);
    ALTER TABLE orders ADD COLUMN note TEXT;
    DROP INDEX idx_orders_customer;
    """
    changes = parse_schema_changes(sql)
    kinds = [c.operation for c in changes]
    assert "create_table" in kinds
    assert "create_index" in kinds
    assert "alter_table" in kinds
    assert "drop_index" in kinds

    create = next(c for c in changes if c.operation == "create_table")
    assert create.table == "orders"
    assert {"id", "customer_id", "status", "total"} <= create.columns

    index = next(c for c in changes if c.operation == "create_index")
    assert index.table == "orders"
    assert index.index == "idx_orders_customer"
    assert index.columns == {"customer_id", "created_at"}

    alter = next(c for c in changes if c.operation == "alter_table")
    assert alter.table == "orders"
    assert "note" in alter.columns

    drop = next(c for c in changes if c.operation == "drop_index")
    assert drop.index == "idx_orders_customer"
    assert drop.table is None


def test_parse_schema_changes_unique_index_and_drop_table_and_column():
    sql = """
    CREATE UNIQUE INDEX ux_orders_code ON orders (code);
    DROP TABLE IF EXISTS legacy_orders;
    ALTER TABLE orders DROP COLUMN obsolete;
    ALTER TABLE orders ALTER COLUMN status TYPE VARCHAR(32);
    """
    changes = parse_schema_changes(sql)

    unique = next(c for c in changes if c.operation == "create_index")
    assert unique.table == "orders"
    assert unique.index == "ux_orders_code"
    assert unique.columns == {"code"}

    dropped = next(c for c in changes if c.operation == "drop_table")
    assert dropped.table == "legacy_orders"

    alters = [c for c in changes if c.operation == "alter_table"]
    assert {c.table for c in alters} == {"orders"}
    assert set().union(*(c.columns for c in alters)) == {"obsolete", "status"}


def test_parse_schema_changes_handles_invalid_sql():
    assert parse_schema_changes("NOT VALID SQL AT ALL ((") == []
