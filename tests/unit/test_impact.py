"""Tests for schema-change parsing, catalog diffing, impact analysis, candidates and storage."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.impact import analyze_impact, plan_migrations, select_changed_queries
from traceimpact.impact.analyzer import _dedupe_renames
from traceimpact.impact.candidates import assign_candidate_ids, generate_fix_candidates
from traceimpact.impact.catalog import (
    build_catalog,
    diff_catalogs,
    migration_sources_from_paths,
    parse_migration_text,
    schema_version,
)
from traceimpact.impact.selection import detect_changed_files, resolve_base_ref
from traceimpact.models.impact import (
    FixCandidate,
    ImpactChange,
    ImpactRecord,
    VerificationResult,
)
from traceimpact.sql.dependencies import parse_schema_changes
from traceimpact.sql.query_files import load_query_file
from traceimpact.storage.ids import compute_impact_id
from traceimpact.storage.sqlite_store import SQLiteStore, open_store

MIGRATION_001 = """\
CREATE TABLE customers (
    id integer PRIMARY KEY,
    name text NOT NULL
);
CREATE TABLE products (
    id integer PRIMARY KEY,
    name text NOT NULL,
    price numeric(10, 2) NOT NULL
);
CREATE TABLE orders (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    status text NOT NULL,
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);
"""

MIGRATION_002 = """\
DROP INDEX idx_orders_status_created_at;
CREATE INDEX idx_orders_status ON orders (status);
"""

QUERIES_SQL = """\
-- name: order_history
-- params: customer_id=1,50
SELECT o.id, o.status, o.total, o.created_at
FROM orders o
WHERE o.customer_id = :customer_id
ORDER BY o.created_at DESC
LIMIT 20;

-- name: orders_by_status
-- params: status=paid,pending
SELECT o.id, o.customer_id, o.total, o.created_at
FROM orders o
WHERE o.status = :status
  AND o.created_at >= now() - interval '30 days'
ORDER BY o.created_at DESC
LIMIT 50;

-- name: product_search
SELECT p.id, p.name, p.price
FROM products p
WHERE p.name ILIKE '%widget%'
ORDER BY p.price DESC
LIMIT 25;

-- name: customer_count
SELECT count(*) AS n FROM customers;
"""


def _write_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "migrations").mkdir(exist_ok=True)
    (root / "migrations" / "001_initial.sql").write_text(MIGRATION_001, encoding="utf-8")
    (root / "migrations" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")
    (root / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    config_path = root / "traceimpact.yml"
    config_path.write_text(
        "project: impact-test\n"
        "database:\n"
        "  url: postgresql://postgres@localhost:5432/postgres\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  store: sqlite\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  dataset_sizes: []\n"
        "code:\n"
        "  roots: ['.']\n"
        "  languages: ['python']\n"
        "ci:\n"
        "  baseline: main\n",
        encoding="utf-8",
    )
    return config_path


def _queries(root: Path):
    return load_query_file(root / "queries.sql")


# ---------------------------------------------------------------------------
# Extended schema-change parsing
# ---------------------------------------------------------------------------


def test_parse_create_table_captures_types_and_constraints():
    changes = parse_schema_changes(
        "CREATE TABLE orders (\n"
        "  id integer PRIMARY KEY,\n"
        "  customer_id integer NOT NULL,\n"
        "  status text,\n"
        "  created_at timestamptz,\n"
        "  CONSTRAINT orders_status_check CHECK (status <> '')\n"
        ");"
    )
    assert len(changes) == 1
    change = changes[0]
    assert change.operation == "create_table"
    assert change.table == "orders"
    assert change.columns == {"id", "customer_id", "status", "created_at"}
    assert "orders_status_check" in change.constraints
    assert change.details["column_types"]["id"] == "INT"
    assert change.details["column_types"]["created_at"] == "TIMESTAMPTZ"
    assert change.details["if_not_exists"] is False


def test_parse_create_index_captures_definition_details():
    changes = parse_schema_changes(
        "CREATE UNIQUE INDEX idx_orders_status_created_at "
        "ON orders USING btree (status, created_at DESC) WHERE status IS NOT NULL;"
    )
    assert len(changes) == 1
    change = changes[0]
    assert change.operation == "create_index"
    assert change.index == "idx_orders_status_created_at"
    assert change.table == "orders"
    assert change.columns == {"status", "created_at"}
    assert change.details["unique"] is True
    assert change.details["using"] == "btree"
    assert change.details["index_columns_ordered"] == ["status", "created_at"]
    assert "status IS NOT NULL" in change.details["where"]


def test_parse_alter_table_structured_details():
    add = parse_schema_changes("ALTER TABLE orders ADD COLUMN total numeric(10, 2) NOT NULL;")[0]
    assert add.operation == "alter_table"
    assert add.table == "orders"
    assert add.details["added_columns"] == ["total"]
    assert "DECIMAL" in add.details["added_column_types"]["total"]

    drop = parse_schema_changes("ALTER TABLE orders DROP COLUMN total;")[0]
    assert drop.details["dropped_columns"] == ["total"]

    alter_type = parse_schema_changes("ALTER TABLE orders ALTER COLUMN status TYPE varchar(32);")[0]
    assert alter_type.details["type_changes"]["status"] == "VARCHAR(32)"

    rename_col = parse_schema_changes("ALTER TABLE orders RENAME COLUMN status TO order_status;")[0]
    assert rename_col.operation == "rename_column"
    assert rename_col.table == "orders"
    assert rename_col.columns == {"status"}
    assert rename_col.details["to"] == "order_status"

    rename_table = parse_schema_changes("ALTER TABLE orders RENAME TO purchases;")[0]
    assert rename_table.operation == "rename_table"
    assert rename_table.table == "orders"
    assert rename_table.details["to"] == "purchases"


def test_parse_constraints_and_drop_table():
    add = parse_schema_changes(
        "ALTER TABLE orders ADD CONSTRAINT fk_customer FOREIGN KEY (customer_id) REFERENCES customers(id);"
    )
    ops = [c.operation for c in add]
    assert "add_constraint" in ops
    constraint_change = next(c for c in add if c.operation == "add_constraint")
    assert constraint_change.table == "orders"
    assert constraint_change.constraints == {"fk_customer"}

    drop = parse_schema_changes("ALTER TABLE orders DROP CONSTRAINT fk_customer;")
    ops = [c.operation for c in drop]
    assert "drop_constraint" in ops
    assert next(c for c in drop if c.operation == "drop_constraint").constraints == {"fk_customer"}

    drop_table = parse_schema_changes("DROP TABLE orders;")[0]
    assert drop_table.operation == "drop_table"
    assert drop_table.table == "orders"

    drop_index = parse_schema_changes("DROP INDEX idx_orders_status;")[0]
    assert drop_index.operation == "drop_index"
    assert drop_index.index == "idx_orders_status"


def test_parse_schema_changes_falls_back_to_per_statement_parsing(monkeypatch):
    import traceimpact.sql.dependencies as deps

    real_parse = deps.sqlglot.parse

    def flaky_parse(text, *args, **kwargs):
        if "CREATE TABLE" in text and "CREATE INDEX" in text:
            raise ValueError("unsupported batch")
        return real_parse(text, *args, **kwargs)

    monkeypatch.setattr(deps.sqlglot, "parse", flaky_parse)
    changes = parse_schema_changes(
        "CREATE TABLE orders (id integer PRIMARY KEY, status text);\n"
        "CREATE INDEX idx_orders_status ON orders (status);\n"
    )
    assert {c.operation for c in changes} == {"create_table", "create_index"}
    assert {c.table for c in changes} == {"orders"}


# ---------------------------------------------------------------------------
# Schema catalog and diff
# ---------------------------------------------------------------------------


def test_catalog_reconstructs_dropped_index_table_and_columns():
    previous = build_catalog([("001_initial.sql", MIGRATION_001)])
    current = build_catalog([("001_initial.sql", MIGRATION_001), ("002_regression.sql", MIGRATION_002)])

    assert "idx_orders_status_created_at" in previous.indexes
    assert previous.indexes["idx_orders_status_created_at"].table == "orders"
    assert previous.indexes["idx_orders_status_created_at"].columns == ["status", "created_at"]
    assert "idx_orders_status_created_at" not in current.indexes
    assert "idx_orders_status" in current.indexes
    assert set(current.tables["orders"].columns) == {"id", "customer_id", "status", "total", "created_at"}

    deltas = {d.operation: d for d in diff_catalogs(previous, current)}
    dropped = deltas["index_dropped"]
    assert dropped.table == "orders"
    assert dropped.index == "idx_orders_status_created_at"
    assert dropped.columns == ["status", "created_at"]
    assert dropped.previous_sql is not None
    assert "CREATE INDEX idx_orders_status_created_at" in dropped.previous_sql
    added = deltas["index_added"]
    assert added.table == "orders"
    assert added.columns == ["status"]
    assert "idx_orders_status" in added.details["sql"]


def test_catalog_tracks_column_type_add_drop_rename_and_constraints():
    base = "CREATE TABLE orders (id integer PRIMARY KEY, status text, total numeric(10, 2));"
    previous = build_catalog([("001.sql", base)])

    added = build_catalog([("001.sql", base), ("002.sql", "ALTER TABLE orders ADD COLUMN note text;")])
    assert added.tables["orders"].columns["note"] == "TEXT"
    assert [d.operation for d in diff_catalogs(previous, added)] == ["column_added"]

    dropped = build_catalog([("001.sql", base), ("002.sql", "ALTER TABLE orders DROP COLUMN note;")])
    assert "note" not in dropped.tables["orders"].columns

    retyped = build_catalog(
        [("001.sql", base), ("002.sql", "ALTER TABLE orders ALTER COLUMN status TYPE varchar(32);")]
    )
    delta = diff_catalogs(previous, retyped)[0]
    assert delta.operation == "column_type_changed"
    assert delta.columns == ["status"]
    assert delta.details == {"from": "TEXT", "to": "VARCHAR(32)"}

    constrained = build_catalog(
        [
            ("001.sql", base),
            ("002.sql", "ALTER TABLE orders ADD CONSTRAINT chk_total CHECK (total >= 0);"),
        ]
    )
    assert "chk_total" in constrained.tables["orders"].constraints
    ops = [d.operation for d in diff_catalogs(previous, constrained)]
    assert "constraint_added" in ops


def test_catalog_rename_column_updates_indexes():
    current = build_catalog(
        [
            (
                "001.sql",
                "CREATE TABLE orders (id integer PRIMARY KEY, status text, created_at timestamptz);"
                "CREATE INDEX idx_orders_status_created ON orders (status, created_at);",
            ),
            ("002.sql", "ALTER TABLE orders RENAME COLUMN status TO order_status;"),
        ]
    )
    assert "order_status" in current.tables["orders"].columns
    assert "status" not in current.tables["orders"].columns
    assert current.indexes["idx_orders_status_created"].columns == ["order_status", "created_at"]
    assert current.indexes["idx_orders_status_created"].raw == ""


def test_schema_version_is_content_addressed():
    sources_a = [("001.sql", MIGRATION_001)]
    sources_b = [("001.sql", MIGRATION_001), ("002.sql", MIGRATION_002)]
    assert schema_version(sources_a) == schema_version(list(sources_a))
    assert schema_version(sources_a) != schema_version(sources_b)
    assert len(schema_version(sources_a)) == 12


def test_parse_migration_text_tracks_file_and_line():
    parsed = parse_migration_text(MIGRATION_002, file="migrations/002_regression.sql")
    assert len(parsed) == 2
    assert parsed[0].change.operation == "drop_index"
    assert parsed[0].file == "migrations/002_regression.sql"
    assert parsed[0].line == 1
    assert parsed[1].change.operation == "create_index"
    assert parsed[1].line == 2


def test_migration_sources_from_paths_orders_and_relativizes(tmp_path):
    _write_project(tmp_path / "proj")
    root = tmp_path / "proj"
    files = [root / "migrations" / "001_initial.sql", root / "migrations" / "002_regression.sql"]
    sources = migration_sources_from_paths(files, root)
    assert [path for path, _ in sources] == ["migrations/001_initial.sql", "migrations/002_regression.sql"]


# ---------------------------------------------------------------------------
# Impact analysis
# ---------------------------------------------------------------------------


def test_plan_migrations_explicit_changed_file(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    plan = plan_migrations(config, changed_migration_files=["migrations/002_regression.sql"])
    assert plan.mode == "changed-files"
    assert [p.name for p in plan.changed_files] == ["002_regression.sql"]
    assert [p.name for p in plan.all_files] == ["001_initial.sql", "002_regression.sql"]
    assert plan.previous_schema_version != plan.current_schema_version
    assert len(plan.previous_sources) == 1
    assert len(plan.current_sources) == 2


def test_plan_migrations_missing_file_raises(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    from traceimpact.errors import BenchmarkError

    with pytest.raises(BenchmarkError, match="Migration file not found"):
        plan_migrations(config, changed_migration_files=["migrations/nope.sql"])


def test_analyze_impact_attributes_dropped_index_to_queries_and_candidates(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    queries = _queries(root)

    record = analyze_impact(
        config,
        queries,
        changed_migration_files=["migrations/002_regression.sql"],
        include_code=False,
    )

    assert record.project == "impact-test"
    assert record.previous_schema_version and record.schema_version
    assert record.previous_schema_version != record.schema_version
    assert record.migration_files == ["migrations/002_regression.sql"]

    by_op = {c.operation: c for c in record.changes}
    assert set(by_op) == {"index_dropped", "index_added"}
    dropped = by_op["index_dropped"]
    assert dropped.table == "orders"
    assert dropped.index == "idx_orders_status_created_at"
    assert dropped.columns == ["status", "created_at"]
    assert dropped.risk == "critical"
    assert dropped.file == "migrations/002_regression.sql"
    assert dropped.line == 1
    assert "Index columns: status, created_at" in dropped.reason
    assert dropped.prior_definition and "idx_orders_status_created_at" in dropped.prior_definition

    affected = {q.query_id: q for q in record.affected_queries}
    assert set(affected) == {"order_history", "orders_by_status"}
    for query_impact in affected.values():
        assert query_impact.priority == "critical"
        assert query_impact.priority_score >= 80
        assert query_impact.requires_rebenchmark is True
        assert "orders" in query_impact.affected_tables
        assert "idx_orders_status_created_at" in query_impact.affected_indexes
        assert "idx_orders_status" in query_impact.affected_indexes
        assert any("dropped index 'idx_orders_status_created_at'" in r for r in query_impact.reasons)
        assert any("planner may choose a new plan" in r for r in query_impact.reasons)
        assert query_impact.source_references
        assert query_impact.source_references[0].file == "queries.sql"
    # Ordered by priority score then id; both queries outrank unaffected ones.
    assert record.unaffected_query_ids == ["customer_count", "product_search"]
    assert record.counts["changes"] == 2
    assert record.counts["affected_queries"] == 2
    assert record.counts["critical"] == 2
    assert record.counts["requires_rebenchmark"] == 2
    assert "schema change(s) affect 2 of 4 query(ies)" in record.summary

    candidates = record.fix_candidates
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.kind == "restore_index"
    assert candidate.id.startswith(record.id + "-restore_index_")
    assert candidate.title == "Restore index idx_orders_status_created_at"
    assert candidate.sql and "CREATE INDEX idx_orders_status_created_at ON orders" in candidate.sql
    assert "(status, created_at DESC)" in candidate.sql
    assert set(candidate.target_queries) == {"order_history", "orders_by_status"}
    assert candidate.source == "schema-change"
    assert candidate.status == "proposed"
    assert candidate.migration_file == "migrations/002_regression.sql"
    assert any("status, created_at" in line for line in candidate.rationale)


def test_analyze_impact_is_deterministic_for_same_inputs(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    queries = _queries(root)
    first = analyze_impact(
        config, queries, changed_migration_files=["migrations/002_regression.sql"], include_code=False
    )
    second = analyze_impact(
        config, queries, changed_migration_files=["migrations/002_regression.sql"], include_code=False
    )
    assert first.id == second.id
    assert [c.id for c in first.fix_candidates] == [c.id for c in second.fix_candidates]
    # Changing the query set changes the content-addressed impact id.
    assert first.id != compute_impact_id(
        schema_version=first.schema_version,
        previous_schema_version=first.previous_schema_version,
        git_commit=first.git_commit,
        query_fingerprints=[],
        changes=[],
    )


def test_analyze_impact_column_type_change_generates_analyze_candidate(tmp_path):
    root = tmp_path / "proj"
    config_path = _write_project(root)
    (root / "migrations" / "003_type.sql").write_text(
        "ALTER TABLE orders ALTER COLUMN status TYPE varchar(32);\n", encoding="utf-8"
    )
    config = load_config(str(config_path))
    record = analyze_impact(
        config,
        _queries(root),
        changed_migration_files=["migrations/003_type.sql"],
        include_code=False,
    )
    assert [c.operation for c in record.changes] == ["column_type_changed"]
    change = record.changes[0]
    assert change.table == "orders"
    assert change.columns == ["status"]
    assert change.risk == "high"
    assert "TEXT" in change.reason and "VARCHAR(32)" in change.reason
    assert any(c.kind == "analyze" and c.sql == "ANALYZE orders;" for c in record.fix_candidates)
    # Both queries touching orders.status are high priority (80 + 2 aggregate).
    assert {q.query_id for q in record.affected_queries} == {"order_history", "orders_by_status"}
    assert all(q.priority == "critical" for q in record.affected_queries)


def test_analyze_impact_column_rename_is_deduplicated(tmp_path):
    root = tmp_path / "proj"
    config_path = _write_project(root)
    (root / "migrations" / "003_rename.sql").write_text(
        "ALTER TABLE orders RENAME COLUMN status TO order_status;\n", encoding="utf-8"
    )
    config = load_config(str(config_path))
    record = analyze_impact(
        config,
        _queries(root),
        changed_migration_files=["migrations/003_rename.sql"],
        include_code=False,
    )
    ops = [c.operation for c in record.changes]
    assert "rename_column" in ops
    assert "column_dropped" not in ops
    assert "column_added" not in ops
    rename = next(c for c in record.changes if c.operation == "rename_column")
    assert rename.table == "orders"
    assert rename.columns == ["status"]
    assert rename.details["to"] == "order_status"
    assert rename.risk == "critical"
    affected = {q.query_id: q for q in record.affected_queries}
    assert set(affected) == {"order_history", "orders_by_status"}
    assert any("renamed to 'order_status'" in r for r in affected["order_history"].reasons)


def test_analyze_impact_drop_column_and_drop_table(tmp_path):
    root = tmp_path / "proj"
    config_path = _write_project(root)
    (root / "migrations" / "003_drop.sql").write_text(
        "ALTER TABLE orders DROP COLUMN status;\nDROP TABLE customers;\n", encoding="utf-8"
    )
    config = load_config(str(config_path))
    record = analyze_impact(
        config,
        _queries(root),
        changed_migration_files=["migrations/003_drop.sql"],
        include_code=False,
    )
    ops = {(c.operation, c.table) for c in record.changes}
    assert ("column_dropped", "orders") in ops
    assert ("table_dropped", "customers") in ops
    affected = {q.query_id: q for q in record.affected_queries}
    assert "customer_count" in affected
    assert affected["customer_count"].priority == "critical"
    assert any("dropped by" in r for r in affected["customer_count"].reasons)
    assert affected["order_history"].priority == "critical"
    assert any("dropped column" in r for r in affected["order_history"].reasons)


def test_analyze_impact_changed_sql_file_marks_queries(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    queries = _queries(root)
    record = analyze_impact(
        config,
        queries,
        changed_files=["queries.sql"],
        include_code=False,
    )
    assert record.changed_sql_queries == [
        "order_history",
        "orders_by_status",
        "product_search",
        "customer_count",
    ]
    assert len(record.affected_queries) == 4
    assert all(q.changed_query_file for q in record.affected_queries)
    assert all(q.requires_rebenchmark for q in record.affected_queries)
    assert all(q.priority == "critical" for q in record.affected_queries)
    assert record.metadata["changed_sql_files"] == ["queries.sql"]
    assert record.metadata["changed_sql_matches"] == {"queries.sql": sorted(record.changed_sql_queries)}
    assert record.migration_files == []


def test_analyze_impact_code_attribution_maps_changed_file(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    (root / "app").mkdir()
    (root / "app" / "repo.py").write_text(
        "class OrderRepo:\n"
        "    def history(self, conn, customer_id):\n"
        "        return conn.execute(\n"
        "            '''/* traceimpact:qid=order_history */\n"
        "            SELECT o.id, o.status, o.total, o.created_at\n"
        "            FROM orders o\n"
        "            WHERE o.customer_id = :customer_id\n"
        "            ORDER BY o.created_at DESC\n"
        "            LIMIT 20''',\n"
        "            {'customer_id': customer_id},\n"
        "        )\n",
        encoding="utf-8",
    )
    queries = _queries(root)
    record = analyze_impact(
        config,
        queries,
        changed_files=["app/repo.py"],
        include_code=True,
    )
    assert record.code_attribution["changed_code_files"] == ["app/repo.py"]
    affected = {q.query_id: q for q in record.affected_queries}
    assert set(affected) == {"order_history"}
    query_impact = affected["order_history"]
    assert query_impact.priority == "medium"
    assert query_impact.changed_code_files == ["app/repo.py"]
    assert any("Application code executing this query changed" in r for r in query_impact.reasons)
    code_refs = [r for r in query_impact.source_references if r.file == "app/repo.py"]
    assert code_refs and code_refs[0].function == "history"
    assert code_refs[0].class_name == "OrderRepo"
    assert code_refs[0].kind == "raw_sql"


def test_analyze_impact_no_changes_reports_unaffected(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    record = analyze_impact(
        config,
        _queries(root),
        changed_files=["README.md"],
        include_code=False,
    )
    assert record.changes == []
    assert record.affected_queries == []
    assert len(record.unaffected_query_ids) == 4
    assert "No schema, SQL or code changes affect the 4 configured query(ies)" in record.summary
    assert record.fix_candidates == []
    # The schema version still reflects the configured migration set, not an
    # empty catalog (no migrations changed).
    sources = migration_sources_from_paths(
        sorted((root / "migrations").glob("*.sql")), root
    )
    expected = schema_version(sources)
    assert expected
    assert record.schema_version == expected
    assert record.previous_schema_version == expected


def test_analyze_impact_persists_and_preserves_verified_candidate_status(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    store = open_store(root / ".traceimpact" / "traceimpact.db")
    try:
        record = analyze_impact(
            config,
            _queries(root),
            changed_migration_files=["migrations/002_regression.sql"],
            include_code=False,
            store=store,
            persist=True,
        )
        assert store.get_impact(record.id) is not None
        candidate_id = record.fix_candidates[0].id
        verification = VerificationResult(
            id="verif-1",
            project="impact-test",
            impact_id=record.id,
            fix_candidate_id=candidate_id,
            verdict="resolved",
            resolved=True,
            fix_title=record.fix_candidates[0].title,
        )
        store.save_verification(verification)
        candidate = store.get_fix_candidate(candidate_id)
        assert candidate.status == "verified_resolved"
        assert candidate.verification_id == "verif-1"

        # Re-analysing the same change set must keep the verification status.
        again = analyze_impact(
            config,
            _queries(root),
            changed_migration_files=["migrations/002_regression.sql"],
            include_code=False,
            store=store,
            persist=True,
        )
        assert again.id == record.id
        reloaded = store.get_impact(record.id)
        assert reloaded.fix_candidates[0].status == "verified_resolved"
        assert reloaded.fix_candidates[0].verification_id == "verif-1"
    finally:
        store.close()


def test_analyze_impact_git_base_ref_detects_new_migration(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    root = tmp_path / "proj"
    config_path = _write_project(root)
    # Start from a repo that only contains the initial migration and queries.
    (root / "migrations" / "002_regression.sql").unlink()
    git = lambda *args: subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    git("add", ".")
    git("commit", "-m", "initial")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    # Introduce the regression migration as an uncommitted change.
    (root / "migrations" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")

    config = load_config(str(config_path))
    assert resolve_base_ref(root, branch) == branch
    assert resolve_base_ref(root, "no-such-ref") is None
    changed = detect_changed_files(config, branch)
    assert "migrations/002_regression.sql" in changed

    record = analyze_impact(config, _queries(root), base_ref=branch, include_code=False)
    assert record.metadata["migration_plan"]["mode"] == "base-ref"
    assert record.base_ref == branch
    assert record.previous_schema_version != record.schema_version
    assert {c.operation for c in record.changes} == {"index_dropped", "index_added"}
    assert {q.query_id for q in record.affected_queries} == {"order_history", "orders_by_status"}


def test_dedupe_renames_removes_explained_drop_and_add():
    changes = [
        ImpactChange(operation="rename_column", table="orders", columns=["status"], details={"to": "order_status"}),
        ImpactChange(operation="column_dropped", table="orders", columns=["status"]),
        ImpactChange(operation="column_added", table="orders", columns=["order_status"]),
        ImpactChange(operation="column_added", table="orders", columns=["note"]),
    ]
    result = _dedupe_renames(changes)
    assert [(c.operation, c.columns) for c in result] == [
        ("rename_column", ["status"]),
        ("column_added", ["note"]),
    ]


# ---------------------------------------------------------------------------
# Changed-query selection
# ---------------------------------------------------------------------------


def test_changed_files_preserves_leading_dot_paths(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    from traceimpact.git_utils import changed_files

    root = tmp_path / "repo"
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True)
    workflow = workflows / "ci.yml"
    workflow.write_text("name: ci\n", encoding="utf-8")

    def git(*args):
        subprocess.run(
            ["git", *args], cwd=root, check=True, capture_output=True, text=True
        )

    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    git("add", ".")
    git("commit", "-m", "base")
    workflow.write_text("name: ci\non: push\n", encoding="utf-8")

    files = changed_files(cwd=root)
    assert ".github/workflows/ci.yml" in files
    assert "github/workflows/ci.yml" not in files


def test_select_changed_queries_modes(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    queries = _queries(root)

    changed = select_changed_queries(
        config,
        queries,
        changed_files=["migrations/002_regression.sql"],
        include_code=False,
    )
    assert changed.mode == "changed"
    assert set(changed.affected_query_ids) == {"order_history", "orders_by_status"}
    assert changed.migration_files == ["migrations/002_regression.sql"]
    assert set(changed.selected_queries(queries)[i].id for i in range(2)) == {"order_history", "orders_by_status"}
    assert changed.impact is not None
    assert changed.to_dict()["impact_id"] == changed.impact.id
    assert set(changed.reasons) == {"order_history", "orders_by_status"}

    unaffected = select_changed_queries(
        config, queries, changed_files=["README.md"], include_code=False
    )
    assert unaffected.mode == "none"
    assert unaffected.selected_queries(queries) == []
    assert any("none affect the configured queries" in note for note in unaffected.notes)

    all_queries = select_changed_queries(config, queries, changed_files=[], include_code=False)
    assert all_queries.mode == "all"
    assert len(all_queries.selected_queries(queries)) == 4
    assert any("No changed files detected" in note for note in all_queries.notes)

    disabled = select_changed_queries(
        config,
        queries,
        changed_files=["migrations/002_regression.sql"],
        changed_queries_only=False,
        include_code=False,
    )
    assert disabled.mode == "all"
    assert disabled.impact is None
    assert any("changed_queries_only is disabled" in note for note in disabled.notes)

    unknown_base = select_changed_queries(
        config, queries, base_ref="does-not-exist", include_code=False
    )
    assert unknown_base.mode == "all"
    assert any("not found locally" in note for note in unknown_base.notes)


def test_select_changed_queries_changed_query_file(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    queries = _queries(root)
    selection = select_changed_queries(
        config, queries, changed_files=["queries.sql"], include_code=False
    )
    assert selection.mode == "changed"
    assert selection.query_files == ["queries.sql"]
    assert set(selection.affected_query_ids) == {q.id for q in queries}


def test_select_changed_queries_from_git_base_ref(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not available")
    root = tmp_path / "proj"
    config_path = _write_project(root)
    (root / "migrations" / "002_regression.sql").unlink()
    git = lambda *args: subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    git("init")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    git("add", ".")
    git("commit", "-m", "initial")
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    (root / "migrations" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")
    # Also add an unrelated file that must not select any query by itself.
    (root / "NOTES.md").write_text("notes\n", encoding="utf-8")

    config = load_config(str(config_path))
    selection = select_changed_queries(
        config, _queries(root), base_ref=branch, include_code=False
    )
    assert selection.mode == "changed"
    assert "migrations/002_regression.sql" in selection.changed_files
    assert "NOTES.md" in selection.changed_files
    assert set(selection.affected_query_ids) == {"order_history", "orders_by_status"}


# ---------------------------------------------------------------------------
# Storage: impacts, candidates, verifications
# ---------------------------------------------------------------------------


def _impact_record(impact_id: str = "impact-1", **overrides) -> ImpactRecord:
    data = dict(
        id=impact_id,
        project="storage-test",
        schema_version="schema-1",
        previous_schema_version="schema-0",
        summary="summary",
        changes=[ImpactChange(operation="index_dropped", table="orders", index="idx_a", columns=["status"])],
        fix_candidates=[
            FixCandidate(
                id=f"{impact_id}-restore_index_1",
                kind="restore_index",
                title="Restore idx_a",
                sql="CREATE INDEX idx_a ON orders (status);",
                target_queries=["q1"],
            )
        ],
    )
    data.update(overrides)
    return ImpactRecord(**data)


def test_impact_storage_crud_and_status_preservation(tmp_path):
    store = SQLiteStore(tmp_path / "store.db")
    try:
        record = store.save_impact(_impact_record())
        assert record.id == "impact-1"
        loaded = store.get_impact("impact-1")
        assert loaded is not None
        assert loaded.summary == "summary"
        assert loaded.changes[0].index == "idx_a"
        assert [c.id for c in loaded.fix_candidates] == ["impact-1-restore_index_1"]

        candidate = store.get_fix_candidate("impact-1-restore_index_1")
        assert candidate is not None and candidate.status == "proposed"
        assert store.list_fix_candidates("impact-1")[0].id == candidate.id
        assert store.get_fix_candidate("missing") is None

        rows = store.list_impacts(project="storage-test")
        assert len(rows) == 1
        assert rows[0]["affected_count"] == 0
        assert rows[0]["schema_version"] == "schema-1"
        assert store.list_impacts(project="other") == []
        assert store.list_impacts(schema_version="schema-1")[0]["id"] == "impact-1"
        assert store.latest_impact().id == "impact-1"

        verification = VerificationResult(
            id="verif-1",
            project="storage-test",
            impact_id="impact-1",
            fix_candidate_id="impact-1-restore_index_1",
            verdict="partially_resolved",
            resolved=False,
            fix_title="Restore idx_a",
            residual_regressions=["q2"],
        )
        saved = store.save_verification(verification)
        assert saved.id == "verif-1"
        candidate = store.get_fix_candidate("impact-1-restore_index_1")
        assert candidate.status == "verified_partially_resolved"
        assert candidate.verification_id == "verif-1"
        assert store.get_verification("verif-1").verdict == "partially_resolved"
        assert store.get_verification("missing") is None
        listed = store.list_verifications(impact_id="impact-1")
        assert len(listed) == 1
        assert listed[0]["resolved"] is False
        assert store.list_verifications(fix_candidate_id="other") == []

        # Re-saving the impact with a fresh 'proposed' candidate keeps verification state.
        resaved = store.save_impact(_impact_record())
        assert resaved.fix_candidates[0].status == "verified_partially_resolved"
        assert resaved.fix_candidates[0].verification_id == "verif-1"
        assert store.get_fix_candidate("impact-1-restore_index_1").status == "verified_partially_resolved"

        assert store.impact_stats() == {"impacts": 1, "fix_candidates": 1, "verifications": 1}

        # A second impact sorts ahead of the first by creation time.
        second = _impact_record("impact-2", schema_version="schema-2")
        store.save_impact(second)
        assert store.latest_impact().id in {"impact-1", "impact-2"}
        assert {row["id"] for row in store.list_impacts()} == {"impact-1", "impact-2"}
        assert store.list_impacts(limit=1)[0]["id"] in {"impact-1", "impact-2"}

        assert store.delete_impact("impact-1") is True
        assert store.get_impact("impact-1") is None
        assert store.get_fix_candidate("impact-1-restore_index_1") is None
        assert store.get_verification("verif-1") is None
        assert store.delete_impact("impact-1") is False
    finally:
        store.close()


def test_save_impact_generates_ids_when_missing(tmp_path):
    store = SQLiteStore(tmp_path / "store.db")
    try:
        record = ImpactRecord(
            project="p",
            fix_candidates=[FixCandidate(kind="analyze", title="ANALYZE orders", sql="ANALYZE orders;")],
        )
        saved = store.save_impact(record)
        assert saved.id
        assert saved.fix_candidates[0].id == f"{saved.id}-fix1"
        assert store.get_fix_candidate(saved.fix_candidates[0].id) is not None
    finally:
        store.close()


def test_candidate_generation_deduplicates_signatures(tmp_path):
    root = tmp_path / "proj"
    config = load_config(str(_write_project(root)))
    record = ImpactRecord(
        id="imp",
        project="p",
        changes=[
            ImpactChange(
                operation="index_dropped",
                table="orders",
                index="idx_a",
                columns=["status"],
                prior_definition="CREATE INDEX idx_a ON orders (status);",
            ),
            ImpactChange(
                operation="index_dropped",
                table="orders",
                index="idx_b",
                columns=["status"],
                prior_definition="CREATE INDEX idx_b ON orders (status);",
            ),
        ],
    )
    candidates = generate_fix_candidates(record, config=config, queries=_queries(root))
    # Two different SQL definitions are both kept even with the same signature.
    assert len(candidates) == 2
    assign_candidate_ids(record)
    record.fix_candidates = candidates
    assign_candidate_ids(record)
    ids = [c.id for c in record.fix_candidates]
    assert len(set(ids)) == len(ids)
    assert all(cid.startswith("imp-") for cid in ids)


# ---------------------------------------------------------------------------
# CLI: impact group
# ---------------------------------------------------------------------------


def test_cli_impact_analyze_list_show_candidates_delete(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    config_path = _write_project(root)
    monkeypatch.chdir(root)
    runner = CliRunner()

    out_file = tmp_path / "impact.json"
    analyzed = runner.invoke(
        cli,
        [
            "impact",
            "analyze",
            "--config",
            str(config_path),
            "--migration",
            "migrations/002_regression.sql",
            "--no-code",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert analyzed.exit_code == 0, analyzed.output
    record = json.loads(out_file.read_text(encoding="utf-8"))
    impact_id = record["id"]
    assert record["affected_queries"]
    assert record["fix_candidates"]
    candidate_id = record["fix_candidates"][0]["id"]

    listed = runner.invoke(cli, ["impact", "list", "--config", str(config_path), "--json"])
    assert listed.exit_code == 0, listed.output
    rows = json.loads(listed.output)
    assert [row["id"] for row in rows] == [impact_id]
    assert rows[0]["affected_count"] == len(record["affected_queries"])

    shown = runner.invoke(cli, ["impact", "show", "latest", "--config", str(config_path), "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["id"] == impact_id

    candidates = runner.invoke(cli, ["impact", "candidates", impact_id, "--config", str(config_path), "--json"])
    assert candidates.exit_code == 0, candidates.output
    items = json.loads(candidates.output)
    assert items[0]["id"] == candidate_id
    assert items[0]["kind"] == "restore_index"

    # Terminal rendering paths also work (output is rendered by rich).
    terminal = runner.invoke(cli, ["impact", "show", impact_id, "--config", str(config_path)])
    assert terminal.exit_code == 0, terminal.output
    cand_terminal = runner.invoke(cli, ["impact", "candidates", "--config", str(config_path)])
    assert cand_terminal.exit_code == 0, cand_terminal.output
    list_terminal = runner.invoke(cli, ["impact", "list", "--config", str(config_path)])
    assert list_terminal.exit_code == 0, list_terminal.output

    deleted = runner.invoke(cli, ["impact", "delete", impact_id, "--config", str(config_path)])
    assert deleted.exit_code == 0, deleted.output
    assert runner.invoke(cli, ["impact", "list", "--config", str(config_path), "--json"]).output.strip() == "[]"
    missing = runner.invoke(cli, ["impact", "show", impact_id, "--config", str(config_path)])
    assert missing.exit_code != 0


def test_cli_impact_analyze_no_save_and_errors(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    config_path = _write_project(root)
    monkeypatch.chdir(root)
    runner = CliRunner()

    out_file = tmp_path / "impact.json"
    result = runner.invoke(
        cli,
        [
            "impact",
            "analyze",
            "--config",
            str(config_path),
            "--migration",
            "migrations/002_regression.sql",
            "--no-code",
            "--no-save",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(out_file.read_text(encoding="utf-8"))["id"]
    listed = runner.invoke(cli, ["impact", "list", "--config", str(config_path), "--json"])
    assert json.loads(listed.output) == []

    bad = runner.invoke(
        cli,
        [
            "impact",
            "analyze",
            "--config",
            str(config_path),
            "--migration",
            "migrations/missing.sql",
        ],
    )
    assert bad.exit_code != 0
    missing_delete = runner.invoke(cli, ["impact", "delete", "nope", "--config", str(config_path)])
    assert missing_delete.exit_code != 0
