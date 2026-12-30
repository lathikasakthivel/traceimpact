"""Tests for advanced PostgreSQL schema modeling and conservative dependency attribution."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from traceimpact.config import Config
from traceimpact.impact.catalog import (
    build_catalog,
    diff_catalogs,
    migration_sources_from_paths,
    parse_migration_text_with_notes,
)
from traceimpact.impact.drift import compare_catalogs, detect_schema_drift
from traceimpact.sql.dependencies import (
    DependencyGraph,
    SchemaChange,
    extract_dependencies,
    parse_schema_changes,
)

_HISTORY = Path(__file__).resolve().parents[1] / "fixtures" / "migrations" / "history"


def _sources():
    return migration_sources_from_paths(sorted(_HISTORY.glob("*.sql")))


def test_catalog_models_advanced_table_column_and_constraint_metadata():
    catalog = build_catalog(_sources()[:1])
    assert set(catalog.tables) == {
        "customers",
        "products",
        "orders",
        "order_items",
        "events",
        "events_2025",
        "events_2026",
    }
    orders = catalog.tables["orders"]
    assert orders.columns["status"] == "order_status"
    assert orders.column_details["total"]["generated"] == "subtotal + tax"
    assert orders.column_details["created_at"]["default"] == "CURRENT_TIMESTAMP"
    assert orders.column_details["status"]["not_null"] is True

    customers = catalog.tables["customers"]
    assert customers.column_details["id"]["identity"] == "always"
    assert customers.column_details["email"]["not_null"] is True

    fks = [c for c in orders.constraint_details if c["kind"] == "foreign_key"]
    assert fks and fks[0]["references_table"] == "customers"
    assert fks[0]["references_columns"] == ["id"]
    unique = [c for c in orders.constraint_details if c["kind"] == "unique"]
    assert unique[0]["name"] == "orders_customer_status_key"
    assert unique[0]["columns"] == ["customer_id", "status"]

    item_fk = [
        c
        for c in catalog.tables["order_items"].constraint_details
        if c.get("name") == "order_items_order_id_fkey"
    ]
    assert item_fk[0]["on_delete"] == "CASCADE"
    assert item_fk[0]["columns"] == ["order_id"]


def test_catalog_models_advanced_indexes_views_sequences_types_and_partitions():
    catalog = build_catalog(_sources()[:1])
    assert set(catalog.indexes) == {
        "idx_orders_customer_created",
        "idx_orders_paid_recent",
        "idx_customers_lower_email",
        "idx_products_sku",
        "idx_products_attributes",
    }
    composite = catalog.indexes["idx_orders_customer_created"]
    assert composite.table == "orders"
    assert composite.columns == ["customer_id", "created_at"]
    assert [t["desc"] for t in composite.terms] == [False, True]

    partial = catalog.indexes["idx_orders_paid_recent"]
    assert partial.include == ["total"]
    assert partial.where == "status = 'paid'"
    assert "INCLUDE (total)" in partial.create_sql()
    assert "WHERE status = 'paid'" in partial.create_sql()

    expression = catalog.indexes["idx_customers_lower_email"]
    assert expression.columns == []
    assert expression.expressions == ["LOWER(email)"]
    assert "LOWER(email)" in expression.create_sql()

    gin = catalog.indexes["idx_products_attributes"]
    assert gin.using == "gin"
    assert gin.terms[0]["opclass"] == "jsonb_path_ops"
    assert catalog.indexes["idx_products_sku"].unique is True

    assert sorted(catalog.views) == ["active_products"]
    assert catalog.views["active_products"].depends_on == ["products"]
    assert sorted(catalog.materialized_views) == ["order_totals_mv"]
    assert catalog.materialized_views["order_totals_mv"].materialized is True

    seq = catalog.sequences["order_number_seq"]
    assert seq.start == "1000" and seq.increment == "1"
    type_def = catalog.types["order_status"]
    assert type_def.kind == "enum"
    assert type_def.values == ["pending", "paid", "shipped", "cancelled"]

    events = catalog.tables["events"]
    assert events.partition_by == "RANGE(occurred_at)"
    partition = catalog.tables["events_2025"]
    assert partition.partition_of == "events"
    assert "2025-01-01" in partition.partition_bound
    assert catalog.notes == []

    serialized = catalog.to_dict()
    assert {"tables", "indexes", "views", "materialized_views", "sequences", "types", "notes"} <= set(serialized)
    assert serialized["indexes"]["idx_orders_paid_recent"]["include"] == ["total"]
    assert serialized["tables"]["orders"]["partition_by"] is None


def test_catalog_diff_reports_advanced_changes_between_history_revisions():
    v1 = build_catalog(_sources()[:1])
    v2 = build_catalog(_sources()[:2])
    deltas = diff_catalogs(v1, v2)
    by_op = {}
    for delta in deltas:
        by_op.setdefault(delta.operation, []).append(delta)

    assert ("constraint_dropped", "order_items", "order_items_order_id_fkey") in {
        (d.operation, d.table, (d.constraints or [None])[0]) for d in deltas
    }
    assert ("constraint_dropped", "orders", "orders_customer_status_key") in {
        (d.operation, d.table, (d.constraints or [None])[0]) for d in deltas
    }
    assert ("constraint_added", "orders", "orders_customer_lifecycle_key") in {
        (d.operation, d.table, (d.constraints or [None])[0]) for d in deltas
    }

    dropped_index = by_op["index_dropped"][0]
    assert dropped_index.index == "idx_orders_customer_created"
    assert dropped_index.table == "orders"
    assert dropped_index.columns == ["customer_id", "created_at"]

    added_index = by_op["index_added"][0]
    assert added_index.index == "idx_orders_lifecycle_created"
    assert "lifecycle_status" in added_index.columns

    view_delta = by_op["view_changed"][0]
    assert view_delta.table == "active_products"
    assert "price > 0" in view_delta.details["to"]

    assert [d.table for d in by_op["materialized_view_dropped"]] == ["order_totals_mv"]
    assert any("lifecycle_status" in delta.columns for delta in by_op["column_added"])
    assert any("status" in delta.columns for delta in by_op["column_dropped"])

    # The rename preserves column metadata and rewrites index/constraint references.
    assert "lifecycle_status" in v2.tables["orders"].columns
    assert "status" not in v2.tables["orders"].columns
    assert v2.indexes["idx_orders_paid_recent"].where == "lifecycle_status = 'paid'"
    assert v2.tables["orders"].constraint_details[-1]["columns"] == ["customer_id", "lifecycle_status"]
    assert v2.tables["orders"].constraint_details[-1]["definition"] == "UNIQUE (customer_id, lifecycle_status)"


def test_view_definition_comparison_normalizes_postgresql_deparser_versions():
    expected = build_catalog(_sources()[:2])
    live = deepcopy(expected)
    # PostgreSQL 13-15 deparse view columns with table qualifiers and padding
    # that PostgreSQL 16+ omits; this is the same view, not schema drift.
    live.views["active_products"].definition = (
        "SELECT products.id,\n"
        "    products.sku,\n"
        "    products.name,\n"
        "    products.price\n"
        "   FROM products\n"
        "  WHERE products.is_active AND products.price > 0::numeric;"
    )
    assert compare_catalogs(expected, live) == []

    live.views["active_products"].definition = (
        "SELECT products.id, products.sku, products.name, products.price "
        "FROM products WHERE products.is_active AND products.price > 10"
    )
    assert any(
        item.operation == "view_changed" and item.table == "active_products"
        for item in compare_catalogs(expected, live)
    )


def test_alter_column_and_rename_operations_are_applied_to_catalog():
    catalog = build_catalog(_sources()[:1])
    catalog.apply(
        SchemaChange(
            "alter_table",
            "orders",
            columns={"tax"},
            details={
                "column_changes": {
                    "tax": [
                        {"action": "drop_not_null"},
                        {"action": "set_default", "default": "0"},
                    ]
                }
            },
        )
    )
    assert catalog.tables["orders"].column_details["tax"]["not_null"] is False
    assert catalog.tables["orders"].column_details["tax"]["default"] == "0"

    catalog.apply(SchemaChange("rename_table", "products", details={"to": "catalog_products"}))
    assert "catalog_products" in catalog.tables and "products" not in catalog.tables
    assert catalog.indexes["idx_products_sku"].table == "catalog_products"
    assert catalog.views["active_products"].depends_on == ["products"]


def test_dynamic_sql_and_ctas_produce_explicit_uncertainty_notes():
    parsed, notes = parse_migration_text_with_notes(
        _sources()[2][1], file=_sources()[2][0]
    )
    ops = [item.change.operation for item in parsed]
    assert "create_table" in ops
    create_index = {
        item.change.index: item.change
        for item in parsed
        if item.change.operation == "create_index"
    }
    assert "idx_orders_archived_at" in create_index
    assert create_index["idx_orders_archived_at"].details["concurrently"] is True
    # Dynamic EXECUTE DDL is recovered but flagged through the notes.
    assert "idx_orders_created_at" in create_index
    assert any("dynamic/conditional" in note for note in notes)

    catalog = build_catalog(_sources())
    assert "archived_orders" in catalog.tables
    assert catalog.tables["archived_orders"].columns == {}
    assert any("CREATE TABLE AS SELECT" in note for note in catalog.notes)
    assert any("Recovered 1 DDL statement" in note for note in catalog.notes)
    assert catalog.indexes["idx_orders_archived_at"].concurrently is True

    ctas = [
        change
        for change in parse_schema_changes(
            "CREATE TABLE archived_orders AS SELECT id FROM orders WHERE archived_at IS NOT NULL;"
        )
        if change.operation == "create_table"
    ][0]
    assert ctas.details["depends_on"] == ["orders"]
    assert ctas.details["as_select"] == "SELECT id FROM orders WHERE archived_at IS NOT NULL"


def test_unqualified_columns_are_inferred_and_not_confirmed():
    deps = extract_dependencies(
        "q1",
        "SELECT o.id, status FROM orders o JOIN customers c ON o.customer_id = c.id WHERE status = 'paid'",
    )
    assert deps.tables == {"orders", "customers"}
    assert deps.columns == {"orders.id", "orders.customer_id", "customers.id"}
    assert deps.inferred_columns == {"status"}
    assert deps.parse_status == "parsed"
    assert any("without a table qualifier" in note for note in deps.notes)

    single = extract_dependencies("q2", "SELECT id, status FROM orders WHERE status = 'paid'")
    assert single.columns == {"orders.id", "orders.status"}
    assert single.inferred_columns == set()
    assert single.notes == []

    unparsed = extract_dependencies("q3", "SELECT ??? FROM")
    assert unparsed.tables == set()
    assert unparsed.parse_status == "unparsed"
    assert unparsed.notes and "could not be parsed" in unparsed.notes[0]


def test_dependency_graph_keeps_inferred_columns_separate_but_conservative():
    graph = DependencyGraph()
    graph.add_query(
        "q1",
        "SELECT o.id, status FROM orders o JOIN customers c ON o.customer_id = c.id WHERE status = 'paid'",
    )
    graph.add_query("q2", "SELECT id, name FROM customers WHERE country = 'US'")
    assert graph.column_queries["orders.id"] == {"q1"}
    assert "orders.status" not in graph.column_queries
    assert graph.inferred_column_queries["status"] == {"q1"}

    # Column change on orders.status: confirmed matches plus inferred fallback
    # restricted to queries that already touch orders.
    affected = graph.affected_queries([SchemaChange("alter_table", "orders", columns={"status"})])
    assert affected == {"q1"}
    # Table-level inclusion remains conservative: every query touching the
    # changed table is flagged, and inferred matches never cross tables.
    graph.add_query("q3", "SELECT o.id, country FROM orders o JOIN customers c ON o.customer_id = c.id")
    assert graph.queries["q3"].inferred_columns == {"country"}
    affected = graph.affected_queries([SchemaChange("alter_table", "orders", columns={"country"})])
    assert affected == {"q1", "q3"}
    affected_customers = graph.affected_queries(
        [SchemaChange("alter_table", "customers", columns={"country"})]
    )
    assert affected_customers == {"q1", "q2", "q3"}
    # A change on a different table is unaffected by the inferred name.
    assert graph.affected_queries([SchemaChange("alter_table", "products", columns={"country"})]) == set()

    payload = graph.to_dict()
    assert payload["queries"]["q1"]["inferred_columns"] == ["status"]
    assert payload["queries"]["q1"]["parse_status"] == "parsed"
    assert payload["inferred_column_queries"]["status"] == ["q1"]


def test_drift_normalizes_expressions_predicates_and_partition_bounds():
    expected = build_catalog(_sources()[:2])
    live = deepcopy(expected)
    live.indexes["idx_orders_paid_recent"].where = "(  LIFECYCLE_STATUS = 'paid'::order_status )"
    live.indexes["idx_customers_lower_email"].expressions = ["LOWER(email)"]
    live.indexes["idx_customers_lower_email"].raw = ""
    live.indexes["idx_orders_lifecycle_created"].raw = ""
    live.tables["events"].partition_by = "RANGE (occurred_at)"
    assert compare_catalogs(expected, live) == []

    # A real predicate change is still reported.
    live.indexes["idx_orders_paid_recent"].where = "lifecycle_status = 'refunded'"
    items = compare_catalogs(expected, live)
    assert any(
        item.operation == "index_changed" and item.index == "idx_orders_paid_recent"
        for item in items
    )

    # Generated columns, partitions, views and sequences are compared too.
    live = deepcopy(expected)
    live.tables["orders"].column_details["total"]["generated"] = "subtotal * 1.1"
    live.tables["events_2025"].partition_bound = "FROM ('2025-06-01') TO ('2026-01-01')"
    live.sequences.pop("order_number_seq")
    live.types["order_status"].values.append("refunded")
    live.views.pop("active_products")
    items = compare_catalogs(expected, live)
    ops = {item.operation for item in items}
    assert {
        "column_generated_changed",
        "table_partition_changed",
        "sequence_dropped",
        "type_changed",
        "view_dropped",
    } <= ops


def test_catalog_uncertainty_notes_are_surfaced_in_drift_reports(tmp_path):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for path in sorted(_HISTORY.glob("*.sql")):
        (migrations / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

    live_catalog = build_catalog(_sources()[:1])
    live_catalog.notes.append("live introspection fallback for custom type")

    class FakeAdapter:
        def connect(self):
            pass

        def close(self):
            pass

        def introspect_catalog(self, schemas=None):
            return deepcopy(live_catalog)

        def server_version(self):
            return "PostgreSQL 16.11 (fake)"

    config = Config(
        project="schema-test",
        database={"url": "postgresql://user:secret@localhost/db"},
        benchmarks={"migrations_dir": str(migrations)},
    )
    config.project_root = str(tmp_path)

    report = detect_schema_drift(config, adapter_factory=lambda *a, **k: FakeAdapter())
    assert any(
        "migration modeling note:" in note and "CREATE TABLE AS SELECT" in note
        for note in report.notes
    )
    assert any(
        "migration modeling note:" in note and "dynamic/conditional" in note
        for note in report.notes
    )
    assert any(
        "live catalog note: live introspection fallback" in note for note in report.notes
    )
    assert "secret" not in (report.live_database or "")
    assert "***" in (report.live_database or "")
    # Archived orders (CTAS) has unknown columns in the static catalog; the
    # drift report records the missing table rather than guessing its columns.
    assert any(
        item.operation == "table_dropped" and item.table == "archived_orders"
        for item in report.items
    )
