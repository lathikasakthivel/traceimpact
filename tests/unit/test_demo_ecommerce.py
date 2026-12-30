"""Static checks that the e-commerce demo assets stay consistent."""

from __future__ import annotations

from pathlib import Path

from traceimpact.cli.helpers import resolve_queries
from traceimpact.code_attribution.extractor import extract_queries_from_file
from traceimpact.code_attribution.mapper import map_queries_to_code
from traceimpact.config import load_config
from traceimpact.impact.catalog import (
    build_catalog,
    migration_sources_from_paths,
    parse_migration_text_with_notes,
)
from traceimpact.impact.drift import compare_catalogs

_DEMO = Path(__file__).resolve().parents[2] / "demo" / "ecommerce"


def test_demo_configs_load_and_expose_the_same_workload():
    healthy = load_config(str(_DEMO / "traceimpact.yml"))
    regression = load_config(str(_DEMO / "traceimpact-regression.yml"))
    assert healthy.project == regression.project == "demo-ecommerce-app"
    assert healthy.benchmarks.migrations_dir == "migrations"
    assert "003_fix.sql" in list(regression.benchmarks.migrations_exclude)
    healthy_queries = resolve_queries(healthy)
    regression_queries = resolve_queries(regression)
    assert [q.id for q in healthy_queries] == [q.id for q in regression_queries]
    assert len(healthy_queries) == 7
    assert sum(len(q.param_combinations()) for q in healthy_queries) == 12


def test_demo_migrations_parse_and_model_relevant_schema_objects():
    paths = sorted((_DEMO / "migrations").glob("*.sql"))
    assert [p.name for p in paths] == [
        "001_schema.sql",
        "002_regression.sql",
        "003_fix.sql",
    ]
    base = build_catalog(migration_sources_from_paths(paths[:1]))
    assert set(base.tables) == {
        "customers",
        "products",
        "orders",
        "order_items",
        "payments",
        "inventory",
    }
    assert "idx_orders_customer_placed" in base.indexes
    assert "idx_orders_status_placed" in base.indexes
    for missing in (
        "idx_order_items_order_id",
        "idx_payments_order_id",
        "idx_inventory_warehouse_qty",
        "idx_products_name_trgm",
    ):
        assert missing not in base.indexes

    regressed = build_catalog(migration_sources_from_paths(paths[:2]))
    assert "idx_orders_customer_placed" not in regressed.indexes
    assert "idx_orders_status_placed" not in regressed.indexes
    assert "idx_orders_customer" in regressed.indexes
    assert "idx_orders_status" in regressed.indexes

    fixed = build_catalog(migration_sources_from_paths(paths))
    assert "idx_orders_customer_placed" in fixed.indexes
    assert "idx_orders_status_placed" in fixed.indexes
    assert "idx_orders_customer" not in fixed.indexes
    assert "idx_order_items_order_id" in fixed.indexes
    assert "idx_payments_order_id" in fixed.indexes

    for path in paths:
        parsed, notes = parse_migration_text_with_notes(
            path.read_text(encoding="utf-8"), file=path.name
        )
        assert parsed
        assert notes == []

    assert compare_catalogs(fixed, regressed)


def test_demo_repository_extracts_raw_and_orm_queries_and_maps_all_queries():
    config = load_config(str(_DEMO / "traceimpact.yml"))
    queries = resolve_queries(config)
    extracted = extract_queries_from_file(_DEMO / "repository.py")
    kinds = {item.kind for item in extracted}
    assert {"raw_sql", "orm_builder"} <= kinds
    assert any(item.orm == "sqlalchemy" for item in extracted)
    assert any(item.function == "customer_orders_n_plus_one" for item in extracted)
    assert len([item for item in extracted if item.kind == "orm_builder"]) >= 7

    links = map_queries_to_code(queries, extracted)
    missing = [query.id for query in queries if query.id not in links]
    assert missing == []
    assert all(link.extracted for link in links.values())


def test_demo_repository_includes_fixed_batched_variant_for_runtime_comparison():
    source = (_DEMO / "repository.py").read_text(encoding="utf-8")
    assert "def customer_orders_n_plus_one" in source
    assert "def customer_orders_batched" in source
    assert "selectinload(Order.items)" in source
    assert "selectinload(Order.payments)" in source


def test_demo_runtime_script_uses_real_instrumentation_analysis_and_comparison():
    script = _DEMO / "scripts" / "runtime_demo.py"
    assert script.is_file()
    source = script.read_text(encoding="utf-8")
    for symbol in (
        "RuntimeRecorder(",
        "instrument_sqlalchemy(",
        "write_capture(",
        "analyze_capture(",
        "compare_captures(",
        "customer_orders_n_plus_one",
        "customer_orders_batched",
    ):
        assert symbol in source
    assert 'default=5' in source
    assert 'DEFAULT_OUTPUT = ROOT / "reports" / "runtime"' in source
