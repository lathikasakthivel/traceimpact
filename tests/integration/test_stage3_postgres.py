"""Stage 3 integration tests against a live PostgreSQL server.

Covers live schema introspection/drift, isolated migration replay, the
empirical DDL lock probe, and composed fix verification on scratch isolation.
Every mutating test creates its own throw-away database and never touches the
configured maintenance database.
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
from traceimpact.benchmark.isolation import replace_database_in_dsn
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import resolve_queries
from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.discovery import mask_dsn
from traceimpact.impact.drift import detect_schema_drift
from traceimpact.impact.locks import analyze_lock_risks, probe_ddl_lock_contention
from traceimpact.impact.verify import verify_fix
from traceimpact.models.impact import FixCandidate, ImpactRecord
from traceimpact.storage.ids import baseline_from_metrics
from traceimpact.storage.sqlite_store import SQLiteStore

pytestmark = pytest.mark.integration

MAINTENANCE_DSN = (
    os.environ.get("TRACEIMPACT_TEST_DATABASE_URL")
    or os.environ.get("PLANGUARD_TEST_DATABASE_URL")
    or "postgresql://postgres@localhost:5432/postgres"
)

SCHEMA_001 = """
CREATE TABLE orders (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    status text NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);
"""

MIGRATION_002 = "DROP INDEX idx_orders_status_created_at;\n"

RESTORE_INDEX_SQL = (
    "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);"
)

SEED_SQL = """
INSERT INTO orders (id, customer_id, status, created_at)
SELECT g,
       (g % 500) + 1,
       (ARRAY['paid', 'pending', 'shipped', 'cancelled'])[(g % 4) + 1],
       now() - ((g % 3650) || ' days')::interval
FROM generate_series(1, 20000) g;
ANALYZE;
"""

QUERIES_SQL = """\
-- name: orders_by_status
-- params: status=paid
SELECT id, status, created_at
FROM orders
WHERE status = :status
ORDER BY created_at DESC
LIMIT 50;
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
    name = f"traceimpact_s3_{uuid.uuid4().hex[:10]}"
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


def _config_text(
    dsn: str,
    migrations_dir: str | None,
    *,
    seed_sql: str | None = None,
    iterations: int = 6,
    warmup: int = 1,
) -> str:
    lines = [
        "project: stage3-integration",
        "database:",
        f"  url: {dsn}",
        "  adapter: postgres",
        "  statement_timeout_ms: 30000",
        "metadata:",
        "  store: sqlite",
        "  path: .traceimpact/traceimpact.db",
        "benchmarks:",
        f"  iterations: {iterations}",
        f"  warmup: {warmup}",
        "  queries:",
        "    - queries.sql",
    ]
    if migrations_dir:
        lines.append(f"  migrations_dir: {migrations_dir}")
    if seed_sql:
        lines.append(f"  seed_sql: {seed_sql}")
    lines.extend(
        [
            "  dataset_sizes: []",
            "isolation:",
            "  mode: scratch",
            "  database: postgres",
            "  keep: false",
            "ci:",
            "  baseline: main",
            "  fail_on: warning",
        ]
    )
    return "\n".join(lines) + "\n"


def _write_drift_project(root: Path, dsn: str, migration_sql: str = SCHEMA_001) -> None:
    (root / "migrations").mkdir(parents=True)
    (root / "migrations" / "001_initial.sql").write_text(migration_sql, encoding="utf-8")
    (root / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    (root / "traceimpact.yml").write_text(
        _config_text(dsn, "migrations", iterations=2, warmup=0), encoding="utf-8"
    )


def _write_verify_project(root: Path, dsn: str) -> None:
    (root / "migrations_base").mkdir(parents=True)
    (root / "migrations_head").mkdir(parents=True)
    (root / "migrations_base" / "001_initial.sql").write_text(SCHEMA_001, encoding="utf-8")
    (root / "migrations_head" / "001_initial.sql").write_text(SCHEMA_001, encoding="utf-8")
    (root / "migrations_head" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")
    (root / "seed.sql").write_text(SEED_SQL, encoding="utf-8")
    (root / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    (root / "traceimpact-base.yml").write_text(
        _config_text(dsn, "migrations_base", seed_sql="seed.sql", iterations=6, warmup=1),
        encoding="utf-8",
    )
    (root / "traceimpact-head.yml").write_text(
        _config_text(dsn, "migrations_head", seed_sql="seed.sql", iterations=6, warmup=1),
        encoding="utf-8",
    )


def _schema_objects(dsn: str) -> dict:
    conn = _connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public' ORDER BY table_name"
            )
            tables = [row[0] for row in cur.fetchall()]
            cur.execute(
                "SELECT indexname FROM pg_indexes "
                "WHERE schemaname = 'public' ORDER BY indexname"
            )
            indexes = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT count(*) FROM orders") if "orders" in tables else None
            row_count = cur.fetchone()[0] if "orders" in tables else 0
        conn.rollback()
        return {"tables": tables, "indexes": indexes, "orders_rows": row_count}
    finally:
        conn.close()


def test_live_introspection_matches_migrations_and_reports_temporary_drift(
    tmp_path, isolated_db
):
    root = tmp_path / "proj"
    _write_drift_project(root, isolated_db)

    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_001)
    finally:
        conn.close()

    # Adapter introspection reads columns, constraints and indexes from catalogs.
    adapter = PostgresAdapter(isolated_db)
    adapter.connect()
    try:
        catalog = adapter.introspect_catalog()
        assert set(catalog.tables) == {"orders"}
        table = catalog.tables["orders"]
        assert set(table.columns) == {"id", "customer_id", "status", "created_at"}
        assert table.columns["id"] == "integer"
        assert "timestamp with time zone" in table.columns["created_at"]
        assert {"primary_key", "not_null"} <= table.constraints
        assert "idx_orders_status_created_at" in catalog.indexes
        index = catalog.indexes["idx_orders_status_created_at"]
        assert index.table == "orders"
        assert index.columns == ["status", "created_at"]
        assert index.unique is False
        assert index.using == "btree"
    finally:
        adapter.close()

    config = load_config(str(root / "traceimpact.yml"))
    in_sync = detect_schema_drift(config)
    assert in_sync.drifted is False, [item.model_dump() for item in in_sync.items]
    assert in_sync.items == []
    assert in_sync.expected_tables == ["orders"]
    assert in_sync.live_tables == ["orders"]
    assert in_sync.server_version and in_sync.server_version.split(".")[0] in {"13", "14", "15", "16"}
    assert in_sync.metadata["mode"] == "live"
    # Reports always mask a password in the target URL (password-free DSNs are unchanged).
    assert in_sync.live_database == mask_dsn(isolated_db)
    userinfo = isolated_db.split("://", 1)[-1].split("@", 1)[0]
    if ":" in userinfo:
        assert in_sync.live_database != isolated_db
        assert ":***@" in (in_sync.live_database or "")

    # Introduce a temporary mismatch on the throw-away database: drop the index.
    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("DROP INDEX idx_orders_status_created_at")
    finally:
        conn.close()

    drifted = detect_schema_drift(config)
    assert drifted.drifted is True
    assert [
        (item.operation, item.direction, item.table, item.index)
        for item in drifted.items
    ] == [
        (
            "index_dropped",
            "missing_in_live",
            "orders",
            "idx_orders_status_created_at",
        )
    ]

    # End-to-end CLI check: drift exits 10 and emits a structured JSON report.
    out_file = tmp_path / "drift.json"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "drift",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 10, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["drifted"] is True
    assert payload["items"][0]["operation"] == "index_dropped"
    assert payload["items"][0]["index"] == "idx_orders_status_created_at"

    # Recreating the index restores in-sync state and a zero exit code.
    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(RESTORE_INDEX_SQL)
    finally:
        conn.close()
    restored = runner.invoke(
        cli,
        [
            "drift",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert restored.exit_code == 0, restored.output
    assert json.loads(out_file.read_text(encoding="utf-8"))["drifted"] is False


def test_replay_applies_migrations_in_isolation_without_touching_target(
    tmp_path, isolated_db
):
    root = tmp_path / "proj"
    _write_drift_project(root, isolated_db)
    # Target database is intentionally empty; only replay will create the schema.
    assert _schema_objects(isolated_db)["tables"] == []

    config = load_config(str(root / "traceimpact.yml"))
    live = detect_schema_drift(config)
    assert live.drifted is True
    assert any(item.operation == "table_dropped" and item.table == "orders" for item in live.items)

    replayed = detect_schema_drift(config, replay=True)
    assert replayed.drifted is False, [item.model_dump() for item in replayed.items]
    assert replayed.items == []
    assert replayed.metadata["mode"] == "replay"
    assert replayed.live_database == "isolated:scratch"
    assert any("Replayed 1 migration file(s)" in note for note in replayed.notes)
    assert replayed.server_version and replayed.server_version.split(".")[0] in {"13", "14", "15", "16"}

    # Replay used a separate scratch database; the target is still empty.
    assert _schema_objects(isolated_db)["tables"] == []

    out_file = tmp_path / "replay.json"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "drift",
            "--config",
            str(root / "traceimpact.yml"),
            "--replay",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["drifted"] is False
    assert payload["metadata"]["mode"] == "replay"
    assert _schema_objects(isolated_db)["tables"] == []


def test_lock_probe_detects_ddl_contention_and_leaves_no_changes(isolated_db):
    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE orders (id integer PRIMARY KEY, status text NOT NULL)")
            cur.execute("INSERT INTO orders (id, status) VALUES (1, 'paid')")
    finally:
        conn.close()

    sql = (
        "CREATE INDEX idx_orders_status ON orders (status);\n"
        "ANALYZE orders;\n"
    )
    risks = analyze_lock_risks(sql)
    create_risk = next(risk for risk in risks if risk.operation == "create_index")
    assert create_risk.table == "orders"
    assert create_risk.lock_mode == "SHARE"
    assert "writes" in create_risk.blocks
    assert any(risk.operation == "analyze" for risk in risks)

    adapter = PostgresAdapter(isolated_db)
    adapter.connect()
    try:
        probe = probe_ddl_lock_contention(adapter, risks, lock_timeout_ms=150)
    finally:
        adapter.close()

    assert probe.measured is True
    assert probe.blocked_writes is True
    assert len(probe.contended) == 1
    assert "create_index on orders (SHARE)" in probe.contended[0]
    assert "150ms" in probe.contended[0]
    assert probe.not_contended == []
    assert probe.skipped == []
    assert probe.notes == []

    # Probe work was rolled back: no index remains and the row is untouched.
    objects = _schema_objects(isolated_db)
    assert objects["indexes"] == ["orders_pkey"]
    assert objects["orders_rows"] == 1


def test_composed_verification_on_scratch_isolation_with_lock_probe_and_throughput(
    tmp_path, isolated_db
):
    root = tmp_path / "proj"
    _write_verify_project(root, isolated_db)

    base_config = load_config(str(root / "traceimpact-base.yml"))
    base_queries = resolve_queries(base_config)
    runs = run_benchmark(base_config, base_queries)
    run = runs[0]
    assert all(q.error is None for q in run.queries), [q.error for q in run.queries]
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        store.save_run(run)
        for metrics in run.queries:
            store.save_baseline(baseline_from_metrics(metrics, run), label="main")

        store.save_impact(
            ImpactRecord(
                id="impact-stage3",
                project="stage3-integration",
                affected_queries=[{"query_id": "orders_by_status", "priority": "critical"}],
                fix_candidates=[
                    FixCandidate(
                        id="restore-index",
                        kind="restore_index",
                        title="Restore composite index",
                        sql=RESTORE_INDEX_SQL,
                        target_queries=["orders_by_status"],
                    ),
                    FixCandidate(
                        id="refresh-stats",
                        kind="analyze",
                        title="Refresh planner statistics",
                        sql="ANALYZE orders;",
                        target_queries=["orders_by_status"],
                    ),
                ],
            )
        )

        head_config = load_config(str(root / "traceimpact-head.yml"))
        queries = resolve_queries(head_config)
        result = verify_fix(
            head_config,
            queries,
            fix_candidate_ids=["restore-index", "refresh-stats"],
            impact_id="impact-stage3",
            concurrency=2,
            store=store,
            persist=True,
        )

        assert result.isolated is True
        assert result.isolation_mode == "scratch"
        assert result.fix_candidate_id is None
        assert result.fix_candidate_ids == ["restore-index", "refresh-stats"]
        assert result.composition is not None
        assert result.composition.compatible is True
        assert [m.candidate_id for m in result.composition.members] == [
            "restore-index",
            "refresh-stats",
        ]
        assert RESTORE_INDEX_SQL in result.composition.combined_sql
        assert "ANALYZE orders;" in result.composition.combined_sql
        assert result.composition.target_queries == ["orders_by_status"]
        expected_sql = RESTORE_INDEX_SQL + "\nANALYZE orders;"
        assert result.fix_sql == expected_sql
        assert result.fix_title == "Composed fix (2 candidate(s))"
        assert result.verdict == "resolved", result.summary + " | " + " | ".join(result.notes)
        assert result.resolved is True
        assert result.residual_regressions == []
        assert result.metadata["before_regressions"] == ["orders_by_status"]
        assert store.get_verification(result.id).fix_candidate_ids == [
            "restore-index",
            "refresh-stats",
        ]

        # Both composed candidates are marked verified.
        for cid in ("restore-index", "refresh-stats"):
            candidate = store.get_fix_candidate(cid)
            assert candidate.status == "verified_resolved"
            assert candidate.verification_id == result.id
        reloaded = store.get_impact("impact-stage3")
        assert {c.id: c.status for c in reloaded.fix_candidates} == {
            "restore-index": "verified_resolved",
            "refresh-stats": "verified_resolved",
        }

        # Lock risk classification and real contention evidence are recorded.
        assert {risk.operation for risk in result.lock_risks} == {"create_index", "analyze"}
        assert result.lock_probe.measured is True
        assert result.lock_probe.blocked_writes is True
        assert any("create_index on orders (SHARE)" in item for item in result.lock_probe.contended)
        assert any("Lock probe:" in item for item in result.tradeoffs)

        # Real concurrent measurements record throughput before and after the fix.
        conc = result.concurrency_cost
        assert conc.measured is True
        assert conc.concurrency == 2
        assert conc.before_throughput_qps and conc.before_throughput_qps > 0
        assert conc.after_throughput_qps and conc.after_throughput_qps > 0
        assert conc.throughput_change_pct is not None
        assert any("throughput changed" in note for note in conc.notes)
        assert result.storage_costs and result.storage_costs[0].actual_mb > 0
    finally:
        store.close()

    # The configured target database was never modified: verification ran in a
    # separate scratch database and dropped it afterwards.
    assert _schema_objects(isolated_db)["tables"] == []
