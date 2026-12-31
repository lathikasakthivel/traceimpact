"""Live PostgreSQL + HypoPG integration tests.

These tests require a reachable PostgreSQL server with the HypoPG extension
available (or already installed). Set ``TRACEIMPACT_REQUIRE_HYPOPG=1`` in CI to
turn a missing extension into a hard failure instead of a skip.

Run with::

    TRACEIMPACT_TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres \
    TRACEIMPACT_REQUIRE_HYPOPG=1 \
    pytest -q -m integration tests/integration/test_hypopg_postgres.py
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
from traceimpact.benchmark.isolation import replace_database_in_dsn
from traceimpact.cli.main import cli
from traceimpact.errors import AdapterError
from traceimpact.models.query import Query
from traceimpact.sql.index_ddl import parse_index_ddl
from traceimpact.sql.parser import fingerprint_sql, to_psycopg_sql

pytestmark = pytest.mark.integration

MAINTENANCE_DSN = (
    os.environ.get("TRACEIMPACT_TEST_DATABASE_URL")
    or os.environ.get("PLANGUARD_TEST_DATABASE_URL")
    or "postgresql://postgres@localhost:5432/postgres"
)
REQUIRE_HYPOPG = os.environ.get("TRACEIMPACT_REQUIRE_HYPOPG", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

SCHEMA_SQL = """
CREATE TABLE orders (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    status text NOT NULL,
    email text NOT NULL,
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL
);
"""

SEED_SQL = """
INSERT INTO orders (id, customer_id, status, email, total, created_at)
SELECT g,
       (g % 200) + 1,
       (ARRAY['paid', 'pending', 'shipped', 'cancelled'])[(g % 4) + 1],
       'user' || g || '@example.com',
       ((g % 500) + 10)::numeric(10, 2),
       now() - ((g % 365) || ' days')::interval
FROM generate_series(1, 5000) g;
ANALYZE orders;
"""

QUERIES_SQL = """-- name: orders_by_customer
-- params: customer_id=5,42
SELECT id, status, total, created_at
FROM orders
WHERE customer_id = :customer_id
ORDER BY created_at DESC
LIMIT 10;

-- name: order_email_lookup
-- params: email=user42@example.com
SELECT id, status, total
FROM orders
WHERE lower(email) = :email
LIMIT 20;
"""


def _connect(dsn: str):
    return psycopg2.connect(dsn, connect_timeout=5)


def _can_connect(dsn: str) -> bool:
    try:
        conn = _connect(dsn)
    except psycopg2.Error:
        return False
    conn.close()
    return True


def _prepare_seeded_database(dsn: str) -> None:
    adapter = PostgresAdapter(dsn)
    adapter.connect()
    try:
        adapter.execute_script(SCHEMA_SQL)
        adapter.execute_script(SEED_SQL)
    finally:
        adapter.close()


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    if not _can_connect(MAINTENANCE_DSN):
        message = f"PostgreSQL is not reachable at {MAINTENANCE_DSN}"
        if REQUIRE_HYPOPG:
            pytest.fail(message + " (TRACEIMPACT_REQUIRE_HYPOPG=1)")
        pytest.skip(message)
    return MAINTENANCE_DSN


@pytest.fixture
def hypopg_available(pg_dsn):
    """Verify HypoPG is available; skip unless TRACEIMPACT_REQUIRE_HYPOPG=1."""
    probe = PostgresAdapter(pg_dsn)
    probe.connect()
    try:
        status = probe.hypopg_status()
    finally:
        probe.close()
    if not (status.get("available") or status.get("installed")):
        message = (
            "HypoPG extension is not available on this PostgreSQL server "
            f"(available={status.get('available')}, installed={status.get('installed')})"
        )
        if REQUIRE_HYPOPG:
            pytest.fail(message + " and TRACEIMPACT_REQUIRE_HYPOPG=1")
        pytest.skip(message)
    return pg_dsn


@pytest.fixture
def hypopg_db(hypopg_available):
    """Create an empty throw-away database on a HypoPG-capable server."""
    pg_dsn = hypopg_available
    name = f"traceimpact_hypo_{uuid.uuid4().hex[:10]}"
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
def seeded_hypopg_dsn(hypopg_db):
    _prepare_seeded_database(hypopg_db)
    return hypopg_db


def test_hypopg_extension_status_install_manual_create_reset_and_non_physical(seeded_hypopg_dsn):
    adapter = PostgresAdapter(seeded_hypopg_dsn)
    adapter.connect()
    try:
        status = adapter.hypopg_status()
        assert status["available"] is True
        assert status["installed"] is False
        assert adapter.ensure_hypopg(allow_create=False) is False
        assert adapter.has_extension("hypopg") is False

        assert adapter.ensure_hypopg(allow_create=True) is True
        status = adapter.hypopg_status()
        assert status["installed"] is True
        assert status["available"] is True
        assert str(status["installed_version"]).startswith("1.")
        assert adapter.has_extension("hypopg") is True
        assert adapter.ensure_hypopg(allow_create=True) is True

        rows = adapter.execute(
            "SELECT indexrelid, indexname FROM hypopg_create_index(%s)",
            ("CREATE INDEX hypothetically_named_idx ON orders (customer_id)",),
        )
        assert rows and rows[0][0] is not None
        listed = adapter.list_hypothetical_indexes()
        assert len(listed) == 1
        assert listed[0]["table_name"] == "orders"
        assert listed[0]["am_name"] == "btree"
        # A hypothetical index never exists as a physical relation/index.
        physical = {idx.name for idx in adapter.list_indexes("orders")}
        assert "hypothetically_named_idx" not in physical
        assert physical == {"orders_pkey"}
        catalog_indexes = {
            row[0]
            for row in adapter.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders'"
            )
        }
        assert catalog_indexes == {"orders_pkey"}
        assert adapter.execute("SELECT to_regclass('public.hypothetically_named_idx')")[0][0] is None

        adapter.hypopg_reset()
        assert adapter.list_hypothetical_indexes() == []
        assert adapter.execute("SELECT 1")[0][0] == 1
    finally:
        adapter.close()


def test_explain_pair_for_composite_partial_and_expression_indexes(seeded_hypopg_dsn):
    adapter = PostgresAdapter(seeded_hypopg_dsn)
    adapter.connect()
    try:
        assert adapter.ensure_hypopg(allow_create=True) is True

        composite_sql = (
            "SELECT id, status, total, created_at FROM orders "
            "WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 10"
        )
        before, after = adapter.explain_with_hypothetical_pair(
            composite_sql,
            "CREATE INDEX hypo_orders_customer_created ON orders (customer_id, created_at);",
            params={"cid": 5},
        )
        assert before.root.total_cost > 0
        assert after.root.total_cost < before.root.total_cost
        assert adapter.list_hypothetical_indexes() == []

        partial_sql = (
            "SELECT id, status, created_at FROM orders "
            "WHERE status = 'paid' ORDER BY created_at DESC LIMIT 10"
        )
        before_p, after_p = adapter.explain_with_hypothetical_pair(
            partial_sql,
            "CREATE INDEX hypo_orders_paid_created ON orders (created_at) WHERE status = 'paid';",
        )
        assert after_p.root.total_cost < before_p.root.total_cost
        assert adapter.list_hypothetical_indexes() == []

        expression_sql = "SELECT id FROM orders WHERE lower(email) = :email LIMIT 20"
        before_e, after_e = adapter.explain_with_hypothetical_pair(
            expression_sql,
            "CREATE INDEX hypo_orders_lower_email ON orders (lower(email));",
            params={"email": "user42@example.com"},
        )
        assert after_e.root.total_cost < before_e.root.total_cost
        assert adapter.list_hypothetical_indexes() == []
        assert adapter.execute("SELECT count(*) FROM orders")[0][0] == 5000
        assert {idx.name for idx in adapter.list_indexes("orders")} == {"orders_pkey"}
        catalog_indexes = {
            row[0]
            for row in adapter.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders'"
            )
        }
        assert catalog_indexes == {"orders_pkey"}
    finally:
        adapter.close()


def test_unsupported_access_method_is_rejected_without_touching_backend(seeded_hypopg_dsn):
    adapter = PostgresAdapter(seeded_hypopg_dsn)
    adapter.connect()
    try:
        assert adapter.ensure_hypopg(allow_create=True) is True
        with pytest.raises(AdapterError, match="does not support") as excinfo:
            adapter.explain_with_hypothetical_pair(
                "SELECT id FROM orders WHERE status = 'paid'",
                "CREATE INDEX hypo_gin ON orders USING gin (status);",
            )
        assert "bloom, brin, btree, hash" in str(excinfo.value)
        # The backend must still be alive and have no leaked hypothetical index.
        assert adapter.execute("SELECT 1")[0][0] == 1
        assert adapter.list_hypothetical_indexes() == []
        assert {idx.name for idx in adapter.list_indexes("orders")} == {"orders_pkey"}
        catalog_indexes = {
            row[0]
            for row in adapter.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders'"
            )
        }
        assert catalog_indexes == {"orders_pkey"}
    finally:
        adapter.close()


def test_index_advisor_verifies_multiple_candidates_and_resets_hypotheticals(seeded_hypopg_dsn):
    adapter = PostgresAdapter(seeded_hypopg_dsn)
    adapter.connect()
    try:
        assert adapter.ensure_hypopg(allow_create=True) is True
        q1 = Query(
            id="orders_by_customer",
            name="orders_by_customer",
            sql=(
                "SELECT id, status, total, created_at FROM orders "
                "WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 10"
            ),
            fingerprint=fingerprint_sql(
                "SELECT id, status, total, created_at FROM orders "
                "WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 10"
            ),
        )
        q2 = Query(
            id="order_email_lookup",
            name="order_email_lookup",
            sql="SELECT id, status, total FROM orders WHERE lower(email) = :email LIMIT 20",
            fingerprint=fingerprint_sql(
                "SELECT id, status, total FROM orders WHERE lower(email) = :email LIMIT 20"
            ),
        )
        plans = {
            "orders_by_customer": adapter.explain(to_psycopg_sql(q1.sql), {"cid": 5}),
            "order_email_lookup": adapter.explain(
                to_psycopg_sql(q2.sql), {"email": "user42@example.com"}
            ),
        }
        params_by_query = {
            "orders_by_customer": {"cid": 5},
            "order_email_lookup": {"email": "user42@example.com"},
        }
        existing = adapter.list_indexes()
        first = recommend_indexes(
            [q1, q2],
            plans=plans,
            existing_indexes=existing,
            adapter=adapter,
            params_by_query=params_by_query,
        )
        assert first.recommendations
        tested = [r for r in first.recommendations if r.hypothetical_tested]
        assert tested, [(r.sql, r.metadata) for r in first.recommendations]
        for rec in tested:
            assert rec.read_cost_before is not None and rec.read_cost_before > 0
            assert rec.read_cost_after is not None and rec.read_cost_after >= 0
            assert rec.estimated_read_improvement_pct is not None
            assert rec.metadata["hypopg_hypothetical_only"] is True
            assert "hypopg_error" not in rec.metadata
        assert any(r.predicate or r.expressions or len(r.columns) >= 2 for r in tested)
        assert any(
            r.metadata.get("hypopg_hypothetical_only") for r in first.recommendations
        )
        notes = " ".join(first.notes)
        assert "no physical indexes were created" in notes
        assert "heuristic" not in notes.lower().replace("heuristic estimates were kept", "")
        assert adapter.list_hypothetical_indexes() == []
        physical_names = {idx.name for idx in adapter.list_indexes("orders")}
        assert physical_names == {"orders_pkey"}
        for rec in first.recommendations:
            parsed = parse_index_ddl(rec.sql)
            assert parsed.name not in physical_names
            assert parsed.name.startswith("idx_")

        # Repeated analysis stays consistent and never accumulates state.
        second = recommend_indexes(
            [q1, q2],
            plans=plans,
            existing_indexes=existing,
            adapter=adapter,
            params_by_query=params_by_query,
        )
        assert [r.sql for r in second.recommendations] == [r.sql for r in first.recommendations]
        assert all(
            r.hypothetical_tested == s.hypothetical_tested
            for r, s in zip(second.recommendations, first.recommendations)
        )
        assert adapter.list_hypothetical_indexes() == []
        assert {idx.name for idx in adapter.list_indexes("orders")} == {"orders_pkey"}
        catalog_indexes = {
            row[0]
            for row in adapter.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'orders'"
            )
        }
        assert catalog_indexes == {"orders_pkey"}
    finally:
        adapter.close()


def test_cli_index_recommend_enables_hypopg_only_in_isolated_scratch_database(
    tmp_path: Path, hypopg_available: str
):
    pg_dsn = hypopg_available
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_schema.sql").write_text(SCHEMA_SQL, encoding="utf-8")
    (tmp_path / "seed.sql").write_text(SEED_SQL, encoding="utf-8")
    (tmp_path / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: hypopg-integration\n"
        "database:\n"
        f"  url: {pg_dsn}\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  store: sqlite\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  iterations: 1\n"
        "  warmup: 0\n"
        "  concurrency: 1\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  seed_sql: seed.sql\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        "  mode: scratch\n"
        "  database: postgres\n"
        "  keep: false\n",
        encoding="utf-8",
    )

    probe = PostgresAdapter(pg_dsn)
    probe.connect()
    try:
        maintenance_db = probe.execute("SELECT current_database()")[0][0]
        maintenance_tables_before = set(probe.list_tables())
        maintenance_hypopg_before = probe.has_extension("hypopg")
        databases_before = {
            row[0] for row in probe.execute("SELECT datname FROM pg_database")
        }
        # The target maintenance database must not contain the demo schema.
        assert "orders" not in maintenance_tables_before
    finally:
        probe.close()

    result = CliRunner().invoke(
        cli,
        ["index", "recommend", "--config", str(config_path), "--format", "json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    index_report = payload["index_report"]
    recommendations = index_report["recommendations"]
    assert recommendations
    assert any(rec.get("hypothetical_tested") for rec in recommendations), index_report["notes"]
    notes = " ".join(index_report["notes"])
    assert "HypoPG" in notes
    assert "verified" in notes.lower()
    assert "no physical indexes were created" in notes
    existing_names = {idx["name"] for idx in index_report["existing_indexes"]}
    assert "orders_pkey" in existing_names
    for rec in recommendations:
        assert parse_index_ddl(rec["sql"]).name not in existing_names

    probe = PostgresAdapter(pg_dsn)
    probe.connect()
    try:
        assert probe.execute("SELECT current_database()")[0][0] == maintenance_db
        assert set(probe.list_tables()) == maintenance_tables_before
        assert probe.has_extension("hypopg") == maintenance_hypopg_before
        databases_after = {
            row[0] for row in probe.execute("SELECT datname FROM pg_database")
        }
        # Scratch databases are named traceimpact_*; transients from other tests
        # are excluded by checking that none remain beyond the fixture set.
        leaked = {
            name
            for name in databases_after - databases_before
            if name.startswith("traceimpact_")
        }
        assert leaked == set()
    finally:
        probe.close()
