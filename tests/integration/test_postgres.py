"""Integration tests against a live PostgreSQL server.

These tests are skipped automatically when PostgreSQL is not reachable at
``TRACEIMPACT_TEST_DATABASE_URL`` (default: ``postgresql://postgres@localhost:5432/postgres``).
The role must be allowed to create databases: every mutating test creates its
own throw-away database and drops it afterwards, so the configured database is
never modified.

Run with::

    pytest -m integration tests/integration
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

import psycopg2
import pytest
from click.testing import CliRunner
from psycopg2 import sql as pg_sql

from traceimpact.adapters.postgres.adapter import PostgresAdapter
from traceimpact.analysis.index_advisor import recommend_indexes
from traceimpact.analysis.regression import compare_run
from traceimpact.benchmark.index_test import test_index as run_index_test
from traceimpact.benchmark.isolation import (
    create_isolation,
    database_name_from_dsn,
    replace_database_in_dsn,
)
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.benchmark.workload import profile_workload, replay_workload, replayable_entries
from traceimpact.cli.helpers import resolve_queries
from traceimpact.cli.main import cli
from traceimpact.config import Config, load_config
from traceimpact.models.index import IndexRecommendation
from traceimpact.reporting.renderers import write_report
from traceimpact.storage.ids import baseline_from_metrics
from traceimpact.storage.sqlite_store import SQLiteStore
from traceimpact.cli.helpers import build_report

pytestmark = pytest.mark.integration

MAINTENANCE_DSN = (
    os.environ.get("TRACEIMPACT_TEST_DATABASE_URL")
    or os.environ.get("PLANGUARD_TEST_DATABASE_URL")
    or "postgresql://postgres@localhost:5432/postgres"
)

SCHEMA_SQL = """
CREATE TABLE customers (
    id integer PRIMARY KEY,
    name text NOT NULL,
    vip boolean NOT NULL DEFAULT false
);
CREATE TABLE products (
    id integer PRIMARY KEY,
    name text NOT NULL,
    category text NOT NULL,
    price numeric(10, 2) NOT NULL
);
CREATE TABLE orders (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    status text NOT NULL,
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE TABLE order_items (
    id integer PRIMARY KEY,
    order_id integer NOT NULL,
    product_id integer NOT NULL,
    quantity integer NOT NULL,
    unit_price numeric(10, 2) NOT NULL
);
"""

SEED_SQL = """
INSERT INTO customers (id, name, vip)
SELECT g, 'Customer ' || g, g % 10 = 0 FROM generate_series(1, 200) g;

INSERT INTO products (id, name, category, price)
SELECT g,
       'Product ' || g || CASE WHEN g % 7 = 0 THEN ' widget' ELSE '' END,
       'cat-' || (g % 8),
       ((g % 97) + 1.5)::numeric(10, 2)
FROM generate_series(1, 200) g;

INSERT INTO orders (id, customer_id, status, total, created_at)
SELECT g,
       (g % 200) + 1,
       (ARRAY['paid', 'pending', 'shipped', 'cancelled'])[(g % 4) + 1],
       ((g % 500) + 10)::numeric(10, 2),
       now() - ((g % 365) || ' days')::interval
FROM generate_series(1, 2000) g;

INSERT INTO order_items (id, order_id, product_id, quantity, unit_price)
SELECT g,
       (g % 2000) + 1,
       (g % 200) + 1,
       (g % 5) + 1,
       ((g % 90) + 2.5)::numeric(10, 2)
FROM generate_series(1, 4000) g;

ANALYZE;
"""

QUERIES_SQL = """-- name: orders_by_customer
-- params: customer_id=5,50
SELECT id, status, total, created_at
FROM orders
WHERE customer_id = :customer_id
ORDER BY created_at DESC
LIMIT 10;

-- name: customer_count
SELECT count(*) AS n FROM customers;
"""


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
    """Create an empty throw-away database and drop it after the test."""
    name = f"traceimpact_it_{uuid.uuid4().hex[:10]}"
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


@pytest.fixture
def seeded_dsn(isolated_db):
    adapter = PostgresAdapter(isolated_db)
    adapter.connect()
    try:
        adapter.execute_script(SCHEMA_SQL)
        adapter.execute_script(SEED_SQL)
    finally:
        adapter.close()
    return isolated_db


def _write_project(tmp_path: Path, dsn: str, *, iterations: int = 6, warmup: int = 2) -> Path:
    """Create a small TraceImpact project on disk and return its config path."""
    (tmp_path / "migrations").mkdir(exist_ok=True)
    (tmp_path / "migrations" / "001_schema.sql").write_text(SCHEMA_SQL, encoding="utf-8")
    (tmp_path / "seed.sql").write_text(SEED_SQL, encoding="utf-8")
    (tmp_path / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: integration-test\n"
        "database:\n"
        f"  url: {dsn}\n"
        "  adapter: postgres\n"
        "  statement_timeout_ms: 30000\n"
        "metadata:\n"
        "  store: sqlite\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        f"  iterations: {iterations}\n"
        f"  warmup: {warmup}\n"
        "  concurrency: 1\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  seed_sql: seed.sql\n"
        "  dataset_sizes: []\n"
        # Sub-millisecond queries on a tiny dataset are noisy; widen the latency
        # threshold and require strong statistical evidence before flagging.
        "thresholds:\n"
        "  latency_pct: 200\n"
        "  buffer_read_pct: 200\n"
        "  p_value: 0.001\n"
        "  min_effect: 0.9\n"
        "  gate_fail_on: warning\n"
        "isolation:\n"
        "  mode: scratch\n"
        "  database: postgres\n"
        "  keep: false\n"
        "ci:\n"
        "  baseline: main\n"
        "  fail_on: warning\n"
        "  report: reports/traceimpact-report.html\n"
        "  json_report: reports/traceimpact-report.json\n"
        "  markdown_report: reports/traceimpact-report.md\n",
        encoding="utf-8",
    )
    return config_path


class TestPostgresAdapter:
    def test_server_version_explain_measure_and_rollback(self, seeded_dsn):
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            version = adapter.server_version()
            assert version and version[0].isdigit()  # e.g. "16.11"

            plan = adapter.explain(
                "SELECT id FROM orders WHERE customer_id = %(customer_id)s", {"customer_id": 5}
            )
            assert plan.root is not None
            assert plan.execution_time_ms is not None and plan.execution_time_ms >= 0
            assert plan.root.node_type

            measurement = adapter.measure(
                "SELECT id FROM orders WHERE customer_id = %(customer_id)s", {"customer_id": 5}
            )
            assert measurement.latency_ms >= 0
            assert measurement.rows_returned == 10  # 2000 orders / 200 customers
            assert measurement.rowcount == 10

            # EXPLAIN ANALYZE must roll back writes.
            before = adapter.execute("SELECT count(*) FROM orders")[0][0]
            adapter.explain(
                "INSERT INTO orders (id, customer_id, status, total, created_at) "
                "VALUES (999999, 1, 'paid', 1.00, now())"
            )
            after = adapter.execute("SELECT count(*) FROM orders")[0][0]
            assert after == before == 2000

            # measure() must roll back writes.
            adapter.measure(
                "INSERT INTO orders (id, customer_id, status, total, created_at) "
                "VALUES (999998, 1, 'paid', 1.00, now())"
            )
            assert adapter.execute("SELECT count(*) FROM orders")[0][0] == 2000
        finally:
            adapter.close()

    def test_list_indexes_relation_stats_and_tables(self, seeded_dsn):
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            adapter.execute_script("CREATE INDEX idx_orders_customer ON orders (customer_id);")
            indexes = adapter.list_indexes("orders")
            names = {idx.name for idx in indexes}
            assert "orders_pkey" in names
            assert "idx_orders_customer" in names
            custom = next(idx for idx in indexes if idx.name == "idx_orders_customer")
            assert custom.table == "orders"
            assert custom.columns == ["customer_id"]
            assert custom.method == "btree"
            assert custom.is_primary is False

            stats = adapter.relation_stats("orders")
            assert stats.table == "orders"
            assert stats.estimated_rows > 0
            assert stats.relation_pages > 0
            assert stats.total_size_bytes > 0
            assert "customer_id" in stats.columns

            tables = adapter.list_tables()
            assert {"customers", "products", "orders", "order_items"} <= set(tables)
            assert adapter.table_exists("orders") is True
            assert adapter.table_exists("does_not_exist") is False
        finally:
            adapter.close()

    def test_has_extension_detection(self, seeded_dsn):
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            assert adapter.has_extension("pg_trgm") in {True, False}
            assert adapter.has_extension("definitely_not_an_extension") is False
        finally:
            adapter.close()


class TestScratchIsolation:
    def test_scratch_session_creates_and_drops_database(self, pg_dsn):
        config = Config(isolation={"mode": "scratch", "database": "postgres", "keep": False})
        provider = create_isolation(config, pg_dsn)

        with provider.session() as info:
            assert info.mode == "scratch"
            assert info.database != database_name_from_dsn(pg_dsn)
            assert info.dsn != pg_dsn
            conn = _connect(info.dsn)
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE probe (id int)")
                cur.execute("INSERT INTO probe VALUES (1)")
                cur.execute("SELECT count(*) FROM probe")
                assert cur.fetchone()[0] == 1
            conn.close()
            scratch_dsn = info.dsn

        with pytest.raises(psycopg2.Error):
            _connect(scratch_dsn)


class TestBenchmarkEndToEnd:
    def test_benchmark_with_migrations_seed_and_isolation(self, tmp_path, pg_dsn):
        config_path = _write_project(tmp_path, pg_dsn)
        config = load_config(str(config_path))
        queries = resolve_queries(config)

        runs = run_benchmark(config, queries)

        assert len(runs) == 1
        run = runs[0]
        assert [q.query_id for q in run.queries] == [
            "orders_by_customer#1",
            "orders_by_customer#2",
            "customer_count",
        ]
        assert all(q.error is None for q in run.queries), [q.error for q in run.queries]
        assert all(q.stats.count == 6 for q in run.queries)
        assert all(q.plan is not None for q in run.queries)
        assert all(q.buffers is not None for q in run.queries)
        assert run.metadata["isolation"] == "scratch"
        assert "orders" in run.metadata["database_context"]["relation_stats"]
        assert run.queries[2].rows_returned == 1  # count(*) returns one row

        # Baseline save → resolve → compare against itself is clean.
        store = SQLiteStore(tmp_path / ".traceimpact" / "traceimpact.db")
        try:
            store.save_run(run)
            for metrics in run.queries:
                store.save_baseline(baseline_from_metrics(metrics, run), label="main")
            baselines, label = store.resolve_baselines("main")
            assert label == "main"
            assert set(baselines) == {q.query_id for q in run.queries}

            comparison = compare_run(baselines, run)
            assert comparison.verdict == "pass"
            assert comparison.counts.get("regressions", 0) == 0
            assert comparison.counts.get("critical", 0) == 0
        finally:
            store.close()

        # Reports render from real data in every format.
        report = build_report(
            config=config,
            title="Integration Report",
            kind="benchmark",
            run=run,
            comparison=comparison,
        )
        for fmt, suffix in (("html", "html"), ("markdown", "md"), ("json", "json")):
            written = write_report(report, tmp_path / f"report.{suffix}", fmt=fmt)
            assert written.is_file() and written.stat().st_size > 0
        payload = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
        assert payload["run"]["id"] == run.id

    def test_cli_benchmark_and_gate_roundtrip(self, tmp_path, pg_dsn):
        config_path = _write_project(tmp_path, pg_dsn)
        runner = CliRunner()

        bench = runner.invoke(cli, ["benchmark", "--config", str(config_path), "--label", "main"])
        assert bench.exit_code == 0, bench.output

        gate = runner.invoke(
            cli,
            [
                "gate",
                "--config",
                str(config_path),
                "--baseline",
                "main",
                "--fail-on",
                "critical",
            ],
        )
        assert gate.exit_code == 0, gate.output
        assert (tmp_path / "reports" / "traceimpact-report.html").is_file()
        assert (tmp_path / "reports" / "traceimpact-report.json").is_file()
        assert (tmp_path / "reports" / "traceimpact-report.md").is_file()

        listed = runner.invoke(
            cli, ["baseline", "list", "--config", str(config_path), "--label", "main", "--json"]
        )
        assert listed.exit_code == 0, listed.output
        items = json.loads(listed.output)
        assert {item["query_name"] for item in items} == {
            "orders_by_customer #1",
            "orders_by_customer #2",
            "customer_count",
        }
        assert len({item["id"] for item in items}) == 3


class TestIndexIntelligence:
    def test_index_test_measures_before_and_after_in_isolation(self, tmp_path, pg_dsn):
        config_path = _write_project(tmp_path, pg_dsn)
        config = load_config(str(config_path))
        queries = resolve_queries(config)
        recommendation = IndexRecommendation(
            table="orders",
            columns=["customer_id", "created_at"],
            method="btree",
            reason="integration test",
            sql="CREATE INDEX idx_orders_customer_created ON orders (customer_id, created_at);",
        )

        report = run_index_test(
            config,
            queries,
            recommendation,
            iterations=4,
            write_sql=(
                "INSERT INTO orders (id, customer_id, status, total, created_at) "
                "VALUES (900000 + (random() * 1000000)::int, 7, 'paid', 10.00, now())"
            ),
            write_iterations=2,
        )

        assert report.applied is True
        assert report.isolated is True
        assert len(report.results) == 3
        assert all(r.error is None for r in report.results), [r.error for r in report.results]
        assert all(r.p95_before_ms >= 0 and r.p95_after_ms >= 0 for r in report.results)
        # The new index must be used for the parameterised customer queries.
        customer_results = [r for r in report.results if r.query_id.startswith("orders_by_customer")]
        assert any(r.plan_changed for r in customer_results)
        assert recommendation.write_cost_before_ms is not None
        assert recommendation.write_cost_after_ms is not None
        assert recommendation.storage_estimate_mb is not None

    def test_index_advisor_recommends_and_respects_existing_index(self, seeded_dsn):
        from traceimpact.sql.query_files import parse_query_text

        query = parse_query_text(
            "-- name: recent_customer_orders\n"
            "SELECT id, status FROM orders\n"
            "WHERE customer_id = :customer_id\n"
            "  AND created_at >= now() - interval '30 days'\n"
            "ORDER BY created_at DESC\n"
            "LIMIT 10;\n"
        )[0]
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            plan = adapter.explain(
                "SELECT id, status FROM orders WHERE customer_id = %(customer_id)s "
                "AND created_at >= now() - interval '30 days' ORDER BY created_at DESC LIMIT 10",
                {"customer_id": 7},
            )
            first = recommend_indexes(
                [query], plans={"recent_customer_orders": plan}, adapter=adapter, use_hypopg=False
            )
            candidates = [
                r for r in first.recommendations if r.table == "orders" and r.method == "btree"
            ]
            assert candidates, first.recommendations
            assert any(
                r.columns[:2] == ["customer_id", "created_at"] for r in candidates
            ), [r.columns for r in candidates]
            assert first.existing_indexes  # introspected from the database

            adapter.execute_script(
                "CREATE INDEX idx_orders_customer_created ON orders (customer_id, created_at);"
            )
            second = recommend_indexes(
                [query], plans={"recent_customer_orders": plan}, adapter=adapter, use_hypopg=False
            )
            covered = [
                r
                for r in second.recommendations
                if r.table == "orders" and r.columns[:2] == ["customer_id", "created_at"]
            ]
            assert covered == []
        finally:
            adapter.close()

    def test_cli_index_recommend_introspects_isolated_database(self, tmp_path, pg_dsn):
        # The target DSN is the maintenance database, which has no demo schema;
        # introspection and plan capture must happen inside the scratch database
        # prepared from migrations/seed.
        config_path = _write_project(tmp_path, pg_dsn, iterations=1, warmup=0)
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "index",
                "recommend",
                "--config",
                str(config_path),
                "--no-hypopg",
                "--format",
                "json",
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        index_report = payload["index_report"]
        existing_names = {idx["name"] for idx in index_report["existing_indexes"]}
        assert "orders_pkey" in existing_names
        assert "customers_pkey" in existing_names
        tables_with_recs = {rec["table"] for rec in index_report["recommendations"]}
        assert "orders" in tables_with_recs
        customer_recs = [
            rec
            for rec in index_report["recommendations"]
            if rec["table"] == "orders" and "customer_id" in rec["columns"]
        ]
        assert customer_recs
        # Heuristic storage/write estimates are populated from the run's database context.
        assert customer_recs[0]["storage_estimate_mb"] is not None

    def test_hypopg_hypothetical_explain_when_available(self, seeded_dsn):
        require_hypopg = os.environ.get("TRACEIMPACT_REQUIRE_HYPOPG", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            status = adapter.hypopg_status()
            if not (status.get("available") or status.get("installed")):
                message = (
                    "hypopg extension is not available on this server "
                    f"(available={status.get('available')}, installed={status.get('installed')})"
                )
                if require_hypopg:
                    pytest.fail(message + " and TRACEIMPACT_REQUIRE_HYPOPG=1")
                pytest.skip(message)
            assert adapter.ensure_hypopg(allow_create=True) is True
            before, after = adapter.explain_with_hypothetical_pair(
                "SELECT id FROM orders WHERE customer_id = 5 ORDER BY created_at DESC LIMIT 10",
                "CREATE INDEX hypo_orders_customer_created ON orders (customer_id, created_at);",
            )
            assert before.root is not None
            assert after.root is not None
            assert before.source == after.source
            # Hypothetical indexes are session-local and always reset afterwards.
            assert adapter.list_hypothetical_indexes() == []
        finally:
            adapter.close()


class TestWorkloadIntelligence:
    def test_profile_and_replay_roundtrip(self, seeded_dsn):
        adapter = PostgresAdapter(seeded_dsn)
        adapter.connect()
        try:
            try:
                adapter.execute_script("CREATE EXTENSION IF NOT EXISTS pg_stat_statements;")
            except Exception as exc:  # pragma: no cover - server configuration dependent
                pytest.skip(f"pg_stat_statements is not available: {exc}")
            if not adapter.has_extension("pg_stat_statements"):
                pytest.skip("pg_stat_statements extension is not installed")
            preload = adapter.execute("SHOW shared_preload_libraries")
            preload_value = " ".join(str(row[0]) for row in preload if row)
            if "pg_stat_statements" not in preload_value:
                pytest.skip("pg_stat_statements is not loaded via shared_preload_libraries")

            for _ in range(3):
                adapter.execute("SELECT count(*) FROM orders WHERE customer_id = 5")
            adapter.execute("SELECT count(*) FROM customers")

            profile = profile_workload(adapter, limit=100, min_calls=1, environment="integration")
            assert profile.entries
            assert profile.total_calls >= 1
            assert any("orders" in entry.query for entry in profile.entries)

            entries = replayable_entries(
                [e for e in profile.entries if e.query.strip().upper().startswith("SELECT")]
            )
            assert entries
            assert any("orders" in entry.query or "customers" in entry.query for entry in entries)
            result = replay_workload(
                lambda: PostgresAdapter(seeded_dsn), entries, concurrency=2, iterations=1
            )
            assert result.errors == 0
            assert result.workload_size == len(entries)
            assert result.p95_ms >= 0
            assert len(result.latencies_ms) >= len(entries)
            assert result.throughput_qps >= 0
        finally:
            adapter.close()
