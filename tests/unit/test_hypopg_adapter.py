"""Unit tests for HypoPG detection/verification in the PostgreSQL adapter."""

from __future__ import annotations

import psycopg2
import pytest

from traceimpact.adapters.postgres.adapter import PostgresAdapter
from traceimpact.errors import AdapterError


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []
        self.description = object()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        self.conn.statements.append((sql, params))
        c = self.conn
        if "pg_available_extensions" in sql:
            if c.available_version is None and c.installed_version is None:
                self.rows = []
            elif c.available_version is None:
                self.rows = [(None, None, c.installed_version)]
            else:
                self.rows = [(c.available_version, "Hypothetical indexes for PostgreSQL", c.installed_version)]
        elif "pg_extension WHERE extname" in sql:
            self.rows = [(1,)] if c.installed_version else []
        elif "FROM pg_proc WHERE proname IN" in sql:
            self.rows = [(name,) for name in c.functions]
        elif "CREATE EXTENSION" in sql:
            if c.fail_create_extension:
                raise psycopg2.ProgrammingError("permission denied to create extension")
            c.installed_version = c.available_version or "1.4.6"
            self.rows = []
        elif "hypopg_list_indexes" in sql:
            if c.fail_view:
                raise psycopg2.ProgrammingError("relation hypopg_list_indexes does not exist")
            self.rows = list(c.list_rows)
        elif "FROM hypopg()" in sql:
            self.rows = list(c.hypopg_rows)
        elif "hypopg_create_index(%s)" in sql:
            if c.fail_create:
                raise psycopg2.OperationalError("hypopg_create_index failed")
            c.created = True
            c.create_calls.append(params)
            self.rows = [(4242, "idx_hypo")]
        elif "hypopg_reset" in sql:
            if c.fail_reset and c.created:
                raise psycopg2.OperationalError("reset failed")
            c.created = False
            self.rows = [(None,)]
        elif sql.lstrip().upper().startswith("EXPLAIN"):
            c.explain_calls.append((sql, params))
            if c.fail_explain_after and c.created:
                raise psycopg2.OperationalError("canceling statement due to statement timeout")
            cost = 12.5 if c.created else 100.0
            node_type = "Index Scan" if c.created else "Seq Scan"
            self.rows = [
                (
                    [
                        {
                            "Plan": {
                                "Node Type": node_type,
                                "Relation Name": "orders",
                                "Plan Rows": 10,
                                "Total Cost": cost,
                                "Startup Cost": 0.0,
                                "Plan Width": 8,
                            },
                            "Planning Time": 0.1,
                        }
                    ],
                )
            ]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows = self.rows
        self.rows = []
        return rows


class _Conn:
    def __init__(
        self,
        *,
        available_version="1.4.6",
        installed_version="1.4.6",
        functions=None,
        **flags,
    ):
        self.available_version = available_version
        self.installed_version = installed_version
        self.functions = (
            list(functions)
            if functions is not None
            else ["hypopg_create_index", "hypopg_reset", "hypopg_reset_index"]
        )
        self.statements = []
        self.create_calls = []
        self.explain_calls = []
        self.rollbacks = 0
        self.commits = 0
        self.created = False
        self.fail_view = flags.get("fail_view", False)
        self.fail_create = flags.get("fail_create", False)
        self.fail_create_extension = flags.get("fail_create_extension", False)
        self.fail_explain_after = flags.get("fail_explain_after", False)
        self.fail_reset = flags.get("fail_reset", False)
        self.list_rows = flags.get(
            "list_rows",
            [(4242, "idx_hypo", "public", "orders", "btree")],
        )
        self.hypopg_rows = flags.get("hypopg_rows", [("idx_hypo", 4242)])
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def rollback(self):
        self.rollbacks += 1

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def _adapter(conn):
    adapter = PostgresAdapter("postgresql://postgres:secret@127.0.0.1:55432/postgres")
    adapter._conn = conn
    adapter._server_version = "16.11"
    adapter._server_version_num = 160011
    return adapter


def test_extension_status_distinguishes_available_and_installed():
    adapter = _adapter(_Conn(available_version="1.4.6", installed_version=None))
    status = adapter.extension_status("hypopg")
    assert status == {
        "name": "hypopg",
        "available": True,
        "installed": False,
        "installed_version": None,
        "default_version": "1.4.6",
        "comment": "Hypothetical indexes for PostgreSQL",
    }
    assert adapter.has_hypopg() is True
    assert adapter.hypopg_installed() is False
    assert adapter.hypopg_available() is True

    adapter = _adapter(_Conn(available_version="1.4.6", installed_version="1.4.6"))
    status = adapter.hypopg_status()
    assert status["installed"] is True
    assert status["installed_version"] == "1.4.6"

    adapter = _adapter(_Conn(available_version=None, installed_version=None))
    status = adapter.hypopg_status()
    assert status["available"] is False
    assert status["installed"] is False
    assert adapter.has_hypopg() is False


def test_extension_status_falls_back_to_has_extension_when_catalog_query_fails():
    adapter = PostgresAdapter("postgresql://u:p@h/db")

    def fake_execute(sql, params=None):
        if "pg_available_extensions" in sql:
            raise AdapterError("catalog unavailable")
        return [(1,)]

    adapter.execute = fake_execute  # type: ignore[method-assign]
    status = adapter.extension_status("hypopg")
    assert status["installed"] is True
    assert status["available"] is False


def test_ensure_hypopg_does_not_create_extension_on_user_database():
    conn = _Conn(available_version="1.4.6", installed_version=None)
    adapter = _adapter(conn)
    assert adapter.ensure_hypopg(allow_create=False) is False
    assert not any("CREATE EXTENSION" in sql for sql, _ in conn.statements)
    assert conn.installed_version is None
    assert adapter.ensure_hypopg() is False
    assert not any("CREATE EXTENSION" in sql for sql, _ in conn.statements)


def test_ensure_hypopg_creates_extension_only_when_explicitly_allowed():
    conn = _Conn(available_version="1.4.6", installed_version=None)
    adapter = _adapter(conn)
    assert adapter.ensure_hypopg(allow_create=True) is True
    create_statements = [sql for sql, _ in conn.statements if "CREATE EXTENSION" in sql]
    assert create_statements == ["CREATE EXTENSION IF NOT EXISTS hypopg"]
    assert conn.installed_version == "1.4.6"
    # Already installed: no additional CREATE EXTENSION.
    assert adapter.ensure_hypopg(allow_create=True) is True
    assert len([sql for sql, _ in conn.statements if "CREATE EXTENSION" in sql]) == 1


@pytest.mark.parametrize(
    "available, installed, message",
    [
        (None, None, "not installed on this database"),
        ("1.4.6", None, "not installed on this database"),
    ],
)
def test_hypopg_ready_info_missing_extension_has_actionable_hints(available, installed, message):
    adapter = _adapter(_Conn(available_version=available, installed_version=installed))
    with pytest.raises(AdapterError, match=message) as excinfo:
        adapter._hypopg_ready_info()
    hint = str(excinfo.value)
    if available:
        assert "available on the server but not enabled" in hint
        assert "CREATE EXTENSION hypopg" in hint
    else:
        assert "Install the HypoPG extension" in hint
        assert "github.com/HypoPG/hypopg" in hint


def test_hypopg_ready_info_rejects_pre_1x_versions():
    adapter = _adapter(_Conn(installed_version="0.9.0"))
    with pytest.raises(AdapterError, match="not supported") as excinfo:
        adapter._hypopg_ready_info()
    assert "DROP EXTENSION hypopg; CREATE EXTENSION hypopg;" in str(excinfo.value)


def test_hypopg_function_validation_reports_incompatible_installations():
    adapter = _adapter(_Conn(functions=["hypopg_reset"]))
    with pytest.raises(AdapterError, match="hypopg_create_index\\(\\) is missing") as excinfo:
        adapter._hypopg_ready_info()
    assert "incompatible" in str(excinfo.value)

    adapter = _adapter(_Conn(functions=["hypopg_create_index"]))
    with pytest.raises(AdapterError, match="neither hypopg_reset\\(\\) nor hypopg_reset_index\\(\\)") as excinfo:
        adapter._hypopg_ready_info()
    assert "supports HypoPG 1.x" in str(excinfo.value)


def test_explain_pair_rejects_unsupported_access_method_before_connecting():
    adapter = PostgresAdapter("postgresql://u:p@h/db")
    with pytest.raises(AdapterError, match="does not support") as excinfo:
        adapter.explain_with_hypothetical_pair(
            "SELECT * FROM orders WHERE id = 1",
            "CREATE INDEX idx_gin ON orders USING gin (payload);",
        )
    assert "bloom, brin, btree, hash" in str(excinfo.value)
    assert adapter._conn is None


def test_explain_pair_resets_around_fresh_explain_and_uses_parameterized_api():
    conn = _Conn()
    adapter = _adapter(conn)
    before, after = adapter.explain_with_hypothetical_pair(
        "SELECT id FROM orders WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 5",
        "CREATE INDEX idx_orders_customer_created ON orders (customer_id, created_at);",
        params={"cid": 5},
    )
    assert before.root.node_type == "Seq Scan"
    assert before.root.total_cost == 100.0
    assert after.root.node_type == "Index Scan"
    assert after.root.total_cost == 12.5
    assert before.source == after.source == "SELECT id FROM orders WHERE customer_id = :cid ORDER BY created_at DESC LIMIT 5"
    # API is called with the DDL bound as a parameter, never concatenated.
    assert conn.create_calls == [("CREATE INDEX idx_orders_customer_created ON orders (customer_id, created_at)",)]
    assert all("CREATE INDEX" not in sql for sql, _ in conn.statements)
    assert len(conn.explain_calls) == 2
    assert all(params == {"cid": 5} for _, params in conn.explain_calls)
    reset_positions = [i for i, (sql, _) in enumerate(conn.statements) if sql == "SELECT hypopg_reset()"]
    assert len(reset_positions) == 2
    explain_positions = [i for i, (sql, _) in enumerate(conn.statements) if sql.startswith("EXPLAIN")]
    assert reset_positions[0] < explain_positions[0] < reset_positions[1]
    assert conn.created is False


def test_explain_pair_falls_back_to_hypopg_reset_index_alias():
    conn = _Conn(functions=["hypopg_create_index", "hypopg_reset_index"])
    adapter = _adapter(conn)
    adapter.explain_with_hypothetical_pair(
        "SELECT id FROM orders WHERE customer_id = 5",
        "CREATE INDEX idx ON orders (customer_id);",
    )
    assert [sql for sql, _ in conn.statements if "hypopg_reset_index()" in sql]
    assert not any("SELECT hypopg_reset()" == sql for sql, _ in conn.statements)


def test_explain_with_hypothetical_returns_only_after_plan():
    conn = _Conn()
    adapter = _adapter(conn)
    plan = adapter.explain_with_hypothetical(
        "SELECT id FROM orders WHERE customer_id = :cid",
        "CREATE INDEX idx ON orders (customer_id);",
        params={"cid": 7},
    )
    assert plan.root.node_type == "Index Scan"
    assert conn.created is False


def test_explain_pair_failure_rolls_back_and_resets_hypothetical_index():
    conn = _Conn(fail_explain_after=True)
    adapter = _adapter(conn)
    with pytest.raises(AdapterError, match="HypoPG EXPLAIN failed") as excinfo:
        adapter.explain_with_hypothetical_pair(
            "SELECT id FROM orders WHERE customer_id = 5",
            "CREATE INDEX idx ON orders (customer_id);",
        )
    assert "statement timeout" in str(excinfo.value)
    assert conn.rollbacks >= 2
    assert conn.created is False
    assert [sql for sql, _ in conn.statements].count("SELECT hypopg_reset()") == 2
    assert adapter._conn is conn


def test_explain_pair_reset_failure_closes_connection_to_avoid_leaked_hypothetical():
    conn = _Conn(fail_reset=True)
    adapter = _adapter(conn)
    # The after-plan is returned, but inability to reset closes the session so
    # the backend-local hypothetical index cannot leak into later operations.
    plan = adapter.explain_with_hypothetical(
        "SELECT id FROM orders WHERE customer_id = 5",
        "CREATE INDEX idx ON orders (customer_id);",
    )
    assert plan.root.node_type == "Index Scan"
    assert conn.closed is True
    assert adapter._conn is None


def test_explain_pair_create_failure_is_wrapped_and_state_reset():
    conn = _Conn(fail_create=True)
    adapter = _adapter(conn)
    with pytest.raises(AdapterError, match="HypoPG EXPLAIN failed") as excinfo:
        adapter.explain_with_hypothetical_pair(
            "SELECT id FROM orders WHERE customer_id = 5",
            "CREATE INDEX idx ON orders (customer_id);",
        )
    assert "hypopg_create_index failed" in str(excinfo.value)
    assert conn.created is False
    assert [sql for sql, _ in conn.statements].count("SELECT hypopg_reset()") == 2


def test_hypopg_reset_requires_installed_extension_and_wraps_errors():
    conn = _Conn(installed_version=None, available_version="1.4.6")
    adapter = _adapter(conn)
    with pytest.raises(AdapterError, match="not installed"):
        adapter.hypopg_reset()

    conn = _Conn(installed_version="1.4.6", fail_reset=True)
    conn.created = True
    adapter = _adapter(conn)
    with pytest.raises(AdapterError, match="HypoPG reset failed"):
        adapter.hypopg_reset()
    assert conn.rollbacks >= 1
    assert conn.created is True


def test_list_hypothetical_indexes_parses_view_and_falls_back_to_srf():
    conn = _Conn()
    adapter = _adapter(conn)
    rows = adapter.list_hypothetical_indexes()
    assert rows == [
        {
            "indexrelid": 4242,
            "index_name": "idx_hypo",
            "schema_name": "public",
            "table_name": "orders",
            "am_name": "btree",
        }
    ]

    conn = _Conn(fail_view=True, hypopg_rows=[("idx_fallback", 99)])
    adapter = _adapter(conn)
    rows = adapter.list_hypothetical_indexes()
    assert rows == [
        {
            "indexrelid": 99,
            "index_name": "idx_fallback",
            "schema_name": None,
            "table_name": None,
            "am_name": None,
        }
    ]

    conn = _Conn(installed_version=None, available_version=None)
    adapter = _adapter(conn)
    assert adapter.list_hypothetical_indexes() == []
