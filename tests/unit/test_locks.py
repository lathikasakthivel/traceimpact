"""Static PostgreSQL lock/rewrite risk classifier and isolated contention probe."""

from __future__ import annotations

import pytest

from traceimpact.impact.locks import analyze_lock_risks, probe_ddl_lock_contention
from traceimpact.models.impact import LockRisk


@pytest.mark.parametrize(
    ("sql", "operation", "lock_mode", "risk", "table", "rewrite", "concurrent"),
    [
        ("CREATE INDEX idx_a ON orders (status);", "create_index", "SHARE", "high", "orders", False, False),
        (
            "CREATE UNIQUE INDEX CONCURRENTLY idx_b ON orders (status);",
            "create_index",
            "SHARE UPDATE EXCLUSIVE",
            "medium",
            "orders",
            False,
            True,
        ),
        ("DROP INDEX idx_old;", "drop_index", "ACCESS EXCLUSIVE", "high", None, False, False),
        (
            "DROP INDEX CONCURRENTLY idx_old;",
            "drop_index",
            "SHARE UPDATE EXCLUSIVE",
            "medium",
            None,
            False,
            True,
        ),
        ("ALTER TABLE orders ADD COLUMN note text;", "alter_table", "ACCESS EXCLUSIVE", "low", "orders", False, False),
        (
            "ALTER TABLE orders ADD COLUMN note text DEFAULT 'x';",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "medium",
            "orders",
            False,
            False,
        ),
        (
            "ALTER TABLE orders ADD COLUMN note uuid DEFAULT gen_random_uuid();",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "critical",
            "orders",
            True,
            False,
        ),
        (
            "ALTER TABLE orders ALTER COLUMN status TYPE varchar(20);",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "critical",
            "orders",
            True,
            False,
        ),
        (
            "ALTER TABLE orders ADD COLUMN x int GENERATED ALWAYS AS (id * 2) STORED;",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "critical",
            "orders",
            True,
            False,
        ),
        (
            "ALTER TABLE orders ALTER COLUMN status SET NOT NULL;",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "high",
            "orders",
            False,
            False,
        ),
        (
            "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (customer_id) REFERENCES customers (id);",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "high",
            "orders",
            False,
            False,
        ),
        (
            "ALTER TABLE orders ADD CONSTRAINT ck CHECK (total > 0) NOT VALID;",
            "alter_table",
            "ACCESS EXCLUSIVE",
            "low",
            "orders",
            False,
            False,
        ),
        (
            "ALTER TABLE orders VALIDATE CONSTRAINT ck;",
            "alter_table",
            "SHARE UPDATE EXCLUSIVE",
            "medium",
            "orders",
            False,
            False,
        ),
        ("ALTER TABLE orders SET LOGGED;", "alter_table", "ACCESS EXCLUSIVE", "high", "orders", True, False),
        ("ALTER TABLE orders SET UNLOGGED;", "alter_table", "ACCESS EXCLUSIVE", "high", "orders", True, False),
        ("REINDEX INDEX idx_a;", "reindex", "ACCESS EXCLUSIVE", "high", "idx_a", False, False),
        (
            "REINDEX INDEX CONCURRENTLY idx_a;",
            "reindex",
            "SHARE UPDATE EXCLUSIVE",
            "medium",
            "idx_a",
            False,
            True,
        ),
        ("VACUUM FULL orders;", "rewrite_table", "ACCESS EXCLUSIVE", "critical", "orders", True, False),
        ("CLUSTER orders USING idx_a;", "rewrite_table", "ACCESS EXCLUSIVE", "critical", "orders", True, False),
        ("TRUNCATE TABLE orders;", "truncate", "ACCESS EXCLUSIVE", "high", "orders", False, False),
        ("DROP TABLE orders;", "drop_table", "ACCESS EXCLUSIVE", "high", "orders", False, False),
        ("CREATE TABLE orders (id int);", "create_table", "ACCESS EXCLUSIVE", "low", "orders", False, False),
        (
            "CREATE MATERIALIZED VIEW mv AS SELECT 1;",
            "create_view",
            "ACCESS EXCLUSIVE",
            "medium",
            "mv",
            True,
            False,
        ),
        (
            "CREATE MATERIALIZED VIEW mv AS SELECT 1 WITH NO DATA;",
            "create_view",
            "ACCESS EXCLUSIVE",
            "medium",
            "mv",
            False,
            False,
        ),
        ("ANALYZE orders;", "analyze", "SHARE UPDATE EXCLUSIVE", "low", "orders", False, False),
        (
            "CREATE TRIGGER trg AFTER INSERT ON orders FOR EACH ROW EXECUTE FUNCTION f();",
            "create_trigger",
            "SHARE ROW EXCLUSIVE",
            "medium",
            "orders",
            False,
            False,
        ),
        ("COMMENT ON TABLE orders IS 'x';", "comment", "SHARE UPDATE EXCLUSIVE", "low", None, False, False),
        (
            "ALTER INDEX idx_a RENAME TO idx_b;",
            "alter_object",
            "ACCESS EXCLUSIVE",
            "medium",
            "idx_a",
            False,
            False,
        ),
    ],
)
def test_static_classifier_maps_statement_families(sql, operation, lock_mode, risk, table, rewrite, concurrent):
    risks = analyze_lock_risks(sql)
    assert len(risks) == 1
    item = risks[0]
    assert item.operation == operation
    assert item.lock_mode == lock_mode
    assert item.risk == risk
    assert item.table == table
    assert item.rewrite is rewrite
    assert item.concurrent is concurrent
    assert item.reason
    assert item.recommendation


def test_classifier_ignores_queries_and_empty_sql():
    assert analyze_lock_risks("") == []
    assert analyze_lock_risks("   \n\t") == []
    assert analyze_lock_risks("SELECT * FROM orders;") == []
    assert analyze_lock_risks("-- CREATE INDEX idx_fake ON orders (id);\nSELECT 1;") == []


def test_classifier_attaches_file_and_line_and_multiple_statements():
    sql = "CREATE INDEX idx_a ON orders (status);\nANALYZE orders;\nSELECT 1;"
    risks = analyze_lock_risks(sql, file="migrations/002.sql")
    assert [r.operation for r in risks] == ["create_index", "analyze"]
    assert all(r.file == "migrations/002.sql" for r in risks)
    assert risks[0].line == 1
    assert risks[1].line == 2


def test_classifier_adds_blocking_context_and_dynamic_conditional_note():
    sql = """DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'idx_x') THEN
    CREATE INDEX idx_x ON orders (status);
  END IF;
END $$;"""
    risks = analyze_lock_risks(sql)
    assert [r.operation for r in risks] == ["create_index"]
    item = risks[0]
    assert item.table == "orders"
    assert item.risk == "high"
    assert "Executed conditionally" in item.reason
    assert "IF NOT EXISTS (SELECT 1 FROM pg_class WHERE relname = 'idx_x')" in item.reason


# ---------------------------------------------------------------------------
# Empirical lock probe
# ---------------------------------------------------------------------------


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.statements.append((sql, params))
        if self.conn.behavior == "raise" and sql.strip().startswith("CREATE"):
            exc = RuntimeError("canceling statement due to lock timeout")
            exc.pgcode = "55P03"
            raise exc
        if self.conn.behavior == "raise-statement" and sql.strip().startswith("CREATE"):
            exc = RuntimeError("canceling statement due to statement timeout")
            exc.pgcode = "57014"
            raise exc
        if self.conn.behavior == "raise-other" and sql.strip().startswith("CREATE"):
            raise RuntimeError("syntax error at or near CREATE")


class _FakeConnection:
    def __init__(self, behavior="ok"):
        self.behavior = behavior
        self.autocommit = True
        self.statements: list[tuple[str, object]] = []
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class _ProbeAdapter:
    def __init__(self, *, dsn="postgresql://scratch/db", exists=True):
        self.dsn = dsn
        self.exists = exists
        self.executed: list[tuple[str, dict]] = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params or {}))
        if "to_regclass" in sql.lower():
            return [(self.exists,)]
        return []


def _create_risk(**overrides) -> LockRisk:
    data = dict(
        statement="CREATE INDEX idx_x ON orders (status);",
        operation="create_index",
        table="orders",
        index="idx_x",
        lock_mode="SHARE",
        blocks=["writes"],
        duration="long",
        risk="high",
    )
    data.update(overrides)
    return LockRisk(**data)


def test_probe_requires_dsn_and_lock_conflicting_targets():
    skipped = probe_ddl_lock_contention(object(), [_create_risk()])
    assert skipped.measured is False
    assert "did not expose a connection string" in skipped.notes[0]

    calls = []

    def connect(*args, **kwargs):  # pragma: no cover - must not be called
        calls.append((args, kwargs))

    concurrent = _create_risk(concurrent=True, lock_mode="SHARE UPDATE EXCLUSIVE")
    no_table = _create_risk(table=None)
    no_risk = probe_ddl_lock_contention(
        _ProbeAdapter(), [concurrent, no_table], connect=connect
    )
    assert no_risk.measured is True
    assert no_risk.blocked_writes is False
    assert no_risk.contended == []
    assert "No lock-conflicting DDL" in no_risk.notes[0]
    assert calls == []


def test_probe_detects_lock_timeout_and_rolls_back():
    connections = []
    behaviors = ["ok", "raise"]

    def connect(dsn, **kwargs):
        assert dsn == "postgresql://scratch/db"
        assert kwargs["connect_timeout"] == 5
        conn = _FakeConnection(behaviors[len(connections)] if len(connections) < len(behaviors) else "ok")
        connections.append(conn)
        return conn

    adapter = _ProbeAdapter()
    result = probe_ddl_lock_contention(
        adapter,
        [_create_risk()],
        lock_timeout_ms=150,
        statement_timeout_ms=1000,
        connect=connect,
    )
    assert result.measured is True
    assert result.blocked_writes is True
    assert result.lock_timeout_ms == 150
    assert len(result.contended) == 1
    assert "create_index on orders (SHARE)" in result.contended[0]
    assert "waited > 150ms" in result.contended[0]
    assert "lock timeout" in result.contended[0]
    assert result.not_contended == []
    assert adapter.executed and "to_regclass" in adapter.executed[0][0]
    assert adapter.executed[0][1] == {"name": "orders"}

    blocker, probe = connections
    assert blocker.statements == [('LOCK TABLE "orders" IN ROW EXCLUSIVE MODE', None)]
    probe_sql = [sql for sql, _ in probe.statements]
    assert probe_sql[0] == "SET LOCAL statement_timeout = %s"
    assert probe_sql[1] == "SET LOCAL lock_timeout = %s"
    assert probe_sql[2] == "CREATE INDEX idx_x ON orders (status);"
    assert blocker.rollbacks >= 1 and probe.rollbacks >= 1
    assert blocker.closed and probe.closed


def test_probe_reports_not_contended_and_statement_timeout():
    connections = []
    behaviors = iter(["ok", "ok"])

    def connect(dsn, **kwargs):
        conn = _FakeConnection(next(behaviors))
        connections.append(conn)
        return conn

    result = probe_ddl_lock_contention(
        _ProbeAdapter(), [_create_risk()], connect=connect
    )
    assert result.measured is True
    assert result.blocked_writes is False
    assert len(result.not_contended) == 1
    assert "completed in" in result.not_contended[0]
    assert "without waiting" in result.not_contended[0]
    assert result.contended == []
    assert all(conn.closed for conn in connections)

    connections = []
    behaviors = iter(["ok", "raise-statement"])

    def connect_timeout(dsn, **kwargs):
        conn = _FakeConnection(next(behaviors))
        connections.append(conn)
        return conn

    timeout = probe_ddl_lock_contention(
        _ProbeAdapter(), [_create_risk()], connect=connect_timeout
    )
    assert timeout.measured is True
    assert timeout.blocked_writes is True
    assert "statement timeout" in timeout.contended[0]


def test_probe_skips_missing_table_and_other_probe_errors():
    calls = []

    def connect(dsn, **kwargs):  # pragma: no cover - missing table skips before connect
        calls.append((dsn, kwargs))
        return _FakeConnection()

    missing = probe_ddl_lock_contention(
        _ProbeAdapter(exists=False), [_create_risk()], connect=connect
    )
    assert missing.measured is False
    assert missing.skipped == ["create_index on orders: table does not exist"]
    assert calls == []
    assert "did not complete any probes" in missing.notes[-1]

    behaviors = iter(["ok", "raise-other"])

    def connect_error(dsn, **kwargs):
        return _FakeConnection(next(behaviors))

    errored = probe_ddl_lock_contention(
        _ProbeAdapter(), [_create_risk()], connect=connect_error
    )
    assert errored.measured is False
    assert errored.blocked_writes is False
    assert errored.contended == []
    assert len(errored.skipped) == 1
    assert "probe error (syntax error at or near CREATE)" in errored.skipped[0]


def test_probe_connection_failure_becomes_note():
    def connect(dsn, **kwargs):
        raise RuntimeError("could not connect")

    result = probe_ddl_lock_contention(
        _ProbeAdapter(), [_create_risk()], connect=connect
    )
    assert result.measured is False
    assert any("DDL lock probe skipped for create_index on orders" in note for note in result.notes)
