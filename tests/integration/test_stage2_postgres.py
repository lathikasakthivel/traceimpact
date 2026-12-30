"""Stage 2 integration tests: impact analysis, counterfactual verification and
PR check workflow against a live PostgreSQL server.

Mutating tests create their own throw-away database (or use scratch isolation)
and never modify the configured maintenance database.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import psycopg2
import pytest
from click.testing import CliRunner
from psycopg2 import sql as pg_sql

from traceimpact.benchmark.isolation import replace_database_in_dsn
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import resolve_queries
from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.impact import analyze_impact
from traceimpact.impact.verify import verify_fix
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

FIX_003 = (
    "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);\n"
    "ANALYZE orders;\n"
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
    name = f"traceimpact_s2_{uuid.uuid4().hex[:10]}"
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


def _write_project(root: Path, dsn: str, *, iterations: int = 8, warmup: int = 2) -> None:
    """Create base + head migration snapshots and two configs sharing one store."""
    (root / "migrations_base").mkdir(parents=True)
    (root / "migrations_head").mkdir(parents=True)
    (root / "migrations_base" / "001_initial.sql").write_text(SCHEMA_001, encoding="utf-8")
    (root / "migrations_head" / "001_initial.sql").write_text(SCHEMA_001, encoding="utf-8")
    (root / "migrations_head" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")
    (root / "fix.sql").write_text(FIX_003, encoding="utf-8")
    (root / "seed.sql").write_text(SEED_SQL, encoding="utf-8")
    (root / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")

    def config_text(migrations_dir: str) -> str:
        return (
            "project: stage2-integration\n"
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
            "  queries:\n"
            "    - queries.sql\n"
            f"  migrations_dir: {migrations_dir}\n"
            "  seed_sql: seed.sql\n"
            "  dataset_sizes: []\n"
            # The post-fix index scan on 20k rows runs in ~1-3 ms, so OS
            # scheduling jitter can exceed a 20% relative threshold. This test
            # verifies the plan-level regression (Seq Scan -> Index Scan) with a
            # 5 ms noise floor so shared-runner timing noise cannot flip the
            # verdict; absolute/relative threshold behaviour is covered by unit tests.
            "thresholds:\n"
            "  min_latency_delta_ms: 5.0\n"
            "isolation:\n"
            "  mode: scratch\n"
            "  database: postgres\n"
            "  keep: false\n"
            "ci:\n"
            "  baseline: main\n"
            "  fail_on: warning\n"
            "  report: reports/check.html\n"
            "  json_report: reports/check.json\n"
            "  markdown_report: reports/check.md\n"
        )

    (root / "traceimpact-base.yml").write_text(config_text("migrations_base"), encoding="utf-8")
    (root / "traceimpact-head.yml").write_text(config_text("migrations_head"), encoding="utf-8")


def _capture_baseline(root: Path) -> SQLiteStore:
    base_config = load_config(str(root / "traceimpact-base.yml"))
    queries = resolve_queries(base_config)
    runs = run_benchmark(base_config, queries)
    run = runs[0]
    assert all(q.error is None for q in run.queries), [q.error for q in run.queries]
    assert run.queries[0].buffers.total_reads < 1000  # index scan on the composite index
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    store.save_run(run)
    for metrics in run.queries:
        store.save_baseline(baseline_from_metrics(metrics, run), label="main")
    return store


def test_impact_analysis_verify_candidate_and_check_cli(tmp_path, isolated_db):
    root = tmp_path / "proj"
    _write_project(root, isolated_db)
    store = _capture_baseline(root)
    try:
        head_config = load_config(str(root / "traceimpact-head.yml"))
        queries = resolve_queries(head_config)
        assert [q.id for q in queries] == ["orders_by_status"]

        impact = analyze_impact(
            head_config,
            queries,
            changed_migration_files=["migrations_head/002_regression.sql"],
            include_code=False,
            store=store,
            persist=True,
        )
        assert impact.id and impact.previous_schema_version != impact.schema_version
        assert {c.operation for c in impact.changes} == {"index_dropped"}
        dropped = impact.changes[0]
        assert dropped.index == "idx_orders_status_created_at"
        assert dropped.table == "orders"
        assert dropped.columns == ["status", "created_at"]
        assert dropped.prior_definition
        assert "CREATE INDEX idx_orders_status_created_at" in dropped.prior_definition
        assert [q.query_id for q in impact.affected_queries] == ["orders_by_status"]
        assert impact.affected_queries[0].priority == "critical"
        assert impact.affected_queries[0].source_references
        assert store.get_impact(impact.id) is not None

        restore = next(c for c in impact.fix_candidates if c.kind == "restore_index")
        assert restore.id.startswith(impact.id + "-restore_index_")
        assert restore.sql and "idx_orders_status_created_at" in restore.sql
        assert restore.target_queries == ["orders_by_status"]

        result = verify_fix(
            head_config,
            queries,
            fix_candidate_id=restore.id,
            impact_id=impact.id,
            store=store,
            persist=True,
        )
        assert result.isolated is True
        assert result.isolation_mode == "scratch"
        assert result.verdict == "resolved", result.summary + " " + " | ".join(result.notes)
        assert result.resolved is True
        assert result.residual_regressions == []
        assert result.metadata["before_regressions"] == ["orders_by_status"]
        assert result.baseline_label == "main"
        assert result.schema_version_before != result.schema_version_after
        q = result.query_results()["orders_by_status"]
        assert q.resolved is True
        assert q.plan_changed is True
        evidence = " ".join([q.diagnosis_summary, *q.evidence, *q.reasons])
        assert "Seq Scan" in evidence and "Index Scan" in evidence
        assert q.diagnosis_root_cause
        assert result.storage_costs and result.storage_costs[0].actual_mb > 0
        assert any("actual size" in item for item in result.tradeoffs)

        candidate = store.get_fix_candidate(restore.id)
        assert candidate.status == "verified_resolved"
        assert candidate.verification_id == result.id
        assert store.get_verification(result.id).verdict == "resolved"
        assert store.get_impact(impact.id).fix_candidates[0].status in {
            "verified_resolved",
            "verified_partially_resolved",
            "proposed",
        }

        # CLI verify with a fix file against the real database.
        out_file = tmp_path / "verify.json"
        runner = CliRunner()
        verified = runner.invoke(
            cli,
            [
                "verify",
                "--config",
                str(root / "traceimpact-head.yml"),
                "--file",
                str(root / "fix.sql"),
                "--format",
                "json",
                "-o",
                str(out_file),
            ],
        )
        assert verified.exit_code == 0, verified.output
        payload = json.loads(out_file.read_text(encoding="utf-8"))
        assert payload["verdict"] == "resolved"
        assert payload["isolated"] is True
        assert payload["isolation_mode"] == "scratch"

        # CLI check: simulate an untracked regression migration in git so
        # changed-query selection runs for real against PostgreSQL.
        if shutil.which("git") is not None:
            head_migration = root / "migrations_head" / "002_regression.sql"
            content = head_migration.read_text(encoding="utf-8")
            head_migration.unlink()
            (root / ".gitignore").write_text(".traceimpact/\nreports/\n", encoding="utf-8")
            git = lambda *args: subprocess.run(  # noqa: E731
                ["git", *args], cwd=root, check=True, capture_output=True, text=True
            )
            git("init")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test User")
            git("add", ".")
            git("commit", "-m", "base")
            head_migration.write_text(content, encoding="utf-8")

            check_file = tmp_path / "check.json"
            checked = runner.invoke(
                cli,
                [
                    "check",
                    "--config",
                    str(root / "traceimpact-head.yml"),
                    "--format",
                    "json",
                    "--no-publish",
                    "--report-dir",
                    str(tmp_path / "reports"),
                    "-o",
                    str(check_file),
                ],
            )
            assert checked.exit_code == 10, checked.output
            check_payload = json.loads(check_file.read_text(encoding="utf-8"))
            assert check_payload["selection"]["mode"] == "changed"
            assert check_payload["selection"]["migration_files"] == [
                "migrations_head/002_regression.sql"
            ]
            assert check_payload["selection"]["affected_query_ids"] == ["orders_by_status"]
            assert check_payload["ok"] is False
            comparison = check_payload["pairs"][0]["comparison"]
            assert comparison["verdict"] == "fail"
            finding = comparison["findings"][0]
            assert finding["query_id"] == "orders_by_status"
            assert finding["classification"] == "regression"
            assert finding["severity"] == "critical"
            assert finding["plan_changed"] is True
            assert Path(check_payload["reports"][0]).is_file()
    finally:
        store.close()


def test_verify_external_index_fix_is_reversible(tmp_path, isolated_db):
    """--allow-external applies and then drops a test index on a live target."""
    root = tmp_path / "proj"
    _write_project(root, isolated_db)
    # Put the isolated database into the regressed schema state without the fix.
    conn = _connect(isolated_db)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_001)
            cur.execute(MIGRATION_002)
            cur.execute(SEED_SQL)
    finally:
        conn.close()

    config_path = root / "external.yml"
    config_path.write_text(
        "project: stage2-external\n"
        "database:\n"
        f"  url: {isolated_db}\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  iterations: 6\n"
        "  warmup: 1\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        "  mode: none\n"
        "ci:\n"
        "  baseline: main\n",
        encoding="utf-8",
    )
    config = load_config(str(config_path))
    queries = resolve_queries(config)

    # Without --allow-external the non-isolated target is refused.
    from traceimpact.errors import IsolationError

    with pytest.raises(IsolationError):
        verify_fix(config, queries, fix_sql=FIX_003, persist=False)
    # A destructive fix is refused even with authorization.
    with pytest.raises(IsolationError):
        verify_fix(
            config,
            queries,
            fix_sql="ALTER TABLE orders ADD COLUMN note text;",
            allow_external=True,
            persist=False,
        )

    result = verify_fix(
        config,
        queries,
        fix_sql=FIX_003,
        allow_external=True,
        persist=False,
    )
    assert result.isolated is False
    assert result.isolation_mode == "none"
    assert any("Dropped test index 'idx_orders_status_created_at'" in note for note in result.notes)

    # The test index was removed; the target schema is unchanged.
    conn = _connect(isolated_db)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('idx_orders_status_created_at')")
            assert cur.fetchone()[0] is None
            cur.execute("SELECT count(*) FROM orders")
            assert cur.fetchone()[0] == 20000
    finally:
        conn.close()
