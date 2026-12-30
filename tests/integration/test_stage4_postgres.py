"""Stage 4 integration tests against a live PostgreSQL server.

Covers advanced schema modeling against real catalog introspection and
reproducible benchmark environment metadata / cache policy. Every test creates
its own throw-away database and never modifies the maintenance database.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg2
import pytest
from psycopg2 import sql as pg_sql

from traceimpact.adapters.postgres.adapter import PostgresAdapter
from traceimpact.analysis.regression import compare_run
from traceimpact.benchmark.isolation import replace_database_in_dsn
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import resolve_queries
from traceimpact.config import load_config
from traceimpact.impact.catalog import build_catalog, migration_sources_from_paths
from traceimpact.impact.drift import compare_catalogs
from traceimpact.sql.parser import split_sql_statements
from traceimpact.storage.ids import baseline_from_metrics

pytestmark = pytest.mark.integration

MAINTENANCE_DSN = os.environ.get(
    "TRACEIMPACT_TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/postgres"
)
_HISTORY = Path(__file__).resolve().parents[1] / "fixtures" / "migrations" / "history"


def _connect(dsn: str):
    return psycopg2.connect(dsn, connect_timeout=3)


def _can_connect(dsn: str) -> bool:
    try:
        conn = _connect(dsn)
    except psycopg2.Error:
        return False
    conn.close()
    return True


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    if not _can_connect(MAINTENANCE_DSN):
        pytest.skip(f"PostgreSQL is not reachable at {MAINTENANCE_DSN}")
    return MAINTENANCE_DSN


@pytest.fixture
def isolated_db(pg_dsn):
    name = f"traceimpact_s4_{uuid.uuid4().hex[:10]}"
    admin = _connect(pg_dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(name)))
    admin.close()
    dsn = replace_database_in_dsn(pg_dsn, name)
    try:
        yield dsn
    finally:
        admin = _connect(pg_dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(name)))
        admin.close()


def test_advanced_migration_history_matches_live_catalog_introspection(isolated_db):
    sources = migration_sources_from_paths(sorted(_HISTORY.glob("*.sql"))[:2])
    expected = build_catalog(sources)

    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        for path in sorted(_HISTORY.glob("*.sql"))[:2]:
            for statement in split_sql_statements(path.read_text(encoding="utf-8")):
                if statement.sql.strip():
                    with conn.cursor() as cur:
                        cur.execute(statement.sql)
    finally:
        conn.close()

    adapter = PostgresAdapter(isolated_db)
    adapter.connect()
    try:
        live = adapter.introspect_catalog()
    finally:
        adapter.close()

    items = compare_catalogs(expected, live)
    assert items == [], [item.model_dump() for item in items]

    assert live.tables["orders"].column_details["total"]["generated"]
    assert live.tables["customers"].column_details["id"]["identity"] == "always"
    assert "idx_orders_paid_recent" in live.indexes
    assert live.indexes["idx_orders_paid_recent"].include == ["total"]
    assert "active_products" in live.views
    assert "order_number_seq" in live.sequences
    assert live.types["order_status"].kind == "enum"
    assert live.tables["events"].partition_by
    assert live.tables["events_2025"].partition_of == "events"


def _write_benchmark_project(root: Path, dsn: str, *, cache_mode: str = "cold") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    queries = root / "queries.sql"
    queries.write_text(
        "-- name: paid_orders\n"
        "-- params: status=paid\n"
        "SELECT id, status, created_at FROM orders WHERE status = :status ORDER BY created_at DESC LIMIT 5;\n",
        encoding="utf-8",
    )
    config = root / "traceimpact.yml"
    config.write_text(
        "project: stage4-repro\n"
        "database:\n"
        f"  url: {dsn}\n"
        "  adapter: postgres\n"
        "isolation:\n"
        "  mode: none\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  iterations: 3\n"
        "  warmup: 1\n"
        "  profile: quick\n"
        f"  cache_mode: {cache_mode}\n"
        "metadata:\n"
        f"  path: {(root / '.traceimpact' / 'traceimpact.db').as_posix()}\n",
        encoding="utf-8",
    )
    return config


def test_environment_metadata_and_cache_policy_are_captured_on_live_postgres(tmp_path, isolated_db):
    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE orders (id integer PRIMARY KEY, status text NOT NULL, created_at timestamptz NOT NULL)"
            )
            cur.execute(
                "INSERT INTO orders SELECT g, (ARRAY['paid', 'pending'])[(g % 2) + 1], now() - (g || ' minutes')::interval "
                "FROM generate_series(1, 200) g"
            )
            cur.execute("ANALYZE orders")
    finally:
        conn.close()

    cold_config = load_config(str(_write_benchmark_project(tmp_path / "cold", isolated_db, cache_mode="cold")))
    cold_run = run_benchmark(cold_config, resolve_queries(cold_config))[0]
    assert all(q.error is None for q in cold_run.queries), [q.error for q in cold_run.queries]
    env = cold_run.metadata["environment"]
    assert env["postgres_version"].split(".")[0] in {"13", "14", "15", "16"}
    assert env["database"] == isolated_db.rsplit("/", 1)[-1]
    assert env["profile"] == "quick"
    assert env["cache_mode"] == "cold"
    assert env["settings"]["shared_buffers"]
    assert env["dataset_size"] is None  # no seed script / dataset size configured
    policy = cold_run.metadata["benchmark_policy"]
    assert policy["profile"] == "quick"
    assert policy["cache_mode"] == "cold"
    metrics = cold_run.queries[0]
    assert metrics.metadata["cache_mode"] == "cold"
    assert "shared buffers" in metrics.metadata["cache_note"]

    store = {metrics.query_id: baseline_from_metrics(metrics, cold_run)}
    warm_config = load_config(str(_write_benchmark_project(tmp_path / "warm", isolated_db, cache_mode="warm")))
    warm_run = run_benchmark(warm_config, resolve_queries(warm_config))[0]
    assert all(q.error is None for q in warm_run.queries), [q.error for q in warm_run.queries]
    assert warm_run.queries[0].metadata["cache_mode"] == "warm"

    report = compare_run(store, warm_run)
    assert report.environment_comparable is False
    assert any("cache_mode" in diff for diff in report.environment_differences)
    assert any("Environment differs" in note for note in report.notes)
