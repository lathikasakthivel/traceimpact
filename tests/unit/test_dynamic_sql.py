"""Static recovery of DDL hidden in dynamic / conditional migration SQL."""

from __future__ import annotations

from pathlib import Path

from traceimpact.config import Config
from traceimpact.impact.analyzer import analyze_impact
from traceimpact.impact.catalog import (
    build_catalog,
    parse_migration_text,
    parse_migration_text_with_notes,
)
from traceimpact.impact.dynamic import analyze_dynamic_sql, extract_dynamic_ddl, mask_literals
from traceimpact.models.query import Query
from traceimpact.sql.parser import fingerprint_sql


def test_mask_literals_preserves_offsets_and_newlines():
    text = "SELECT 'CREATE INDEX fake ON x (y)';\n-- DROP INDEX gone;\n/* ALTER TABLE x */\n\"Col\""
    masked = mask_literals(text)
    assert len(masked) == len(text)
    assert masked.count("\n") == text.count("\n")
    assert "fake" not in masked
    assert "DROP INDEX" not in masked
    assert "ALTER TABLE" not in masked
    # Double-quoted identifiers remain visible.
    assert '"Col"' in masked


def test_analyze_empty_input_returns_no_statements():
    assert analyze_dynamic_sql("").statements == []
    assert analyze_dynamic_sql("   \n\t").statements == []
    assert extract_dynamic_ddl("SELECT 1;") == []


def test_do_block_recovers_guarded_ddl_and_condition():
    sql = """DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'idx_orders_status') THEN
    CREATE INDEX idx_orders_status ON orders (status);
  END IF;
END $$;"""
    result = analyze_dynamic_sql(sql)
    assert len(result.statements) == 1
    statement = result.statements[0]
    assert statement.sql == "CREATE INDEX idx_orders_status ON orders (status)"
    assert statement.conditional == (
        "IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'idx_orders_status')"
    )
    assert statement.dynamic is True
    assert statement.line_offset == 3
    assert statement.note == "DDL inside a procedural/conditional block"
    assert result.unresolved == []
    assert any("Recovered 1 DDL" in note for note in result.notes)


def test_do_block_supports_language_clause_and_tagged_dollar_quotes():
    sql = """DO LANGUAGE plpgsql $body$
BEGIN
  IF to_regclass('public.orders') IS NULL THEN
    CREATE TABLE orders (id int);
  END IF;
END
$body$;"""
    statements = extract_dynamic_ddl(sql)
    assert [s.sql for s in statements] == ["CREATE TABLE orders (id int)"]
    assert statements[0].conditional == "IF to_regclass('public.orders') IS NULL"
    assert statements[0].line_offset == 3


def test_do_block_supports_single_quoted_body():
    statements = extract_dynamic_ddl(
        "DO 'BEGIN CREATE INDEX idx_single ON orders (id); END';"
    )
    assert [s.sql for s in statements] == ["CREATE INDEX idx_single ON orders (id)"]


def test_execute_format_and_concatenation_are_evaluated_conservatively():
    format_sql = """DO $$
BEGIN
  EXECUTE format('CREATE INDEX %I ON %I (%I)', 'idx_orders_status', 'orders', 'status');
END $$;"""
    statements = extract_dynamic_ddl(format_sql)
    assert [s.sql for s in statements] == [
        "CREATE INDEX idx_orders_status ON orders (status)"
    ]
    assert statements[0].note == "EXECUTE inside a procedural/conditional block"

    top_level = extract_dynamic_ddl(
        "EXECUTE 'CREATE INDEX ' || quote_ident('idx_b') || ' ON ' || quote_ident('orders') "
        "|| ' (' || quote_ident('status') || ')';"
    )
    assert [s.sql for s in top_level] == [
        'CREATE INDEX "idx_b" ON "orders" ("status")'
    ]
    assert top_level[0].note == "top-level EXECUTE"

    # %L quotes string literals while numeric values stay numeric.
    literal = extract_dynamic_ddl(
        "EXECUTE format('ALTER TABLE %I ADD COLUMN %I text DEFAULT %L', 'orders', 'note', 'x');"
    )
    assert [s.sql for s in literal] == [
        "ALTER TABLE orders ADD COLUMN note text DEFAULT 'x'"
    ]


def test_unresolved_dynamic_execute_is_reported_not_guessed():
    sql = """DO $$ DECLARE
  tbl text;
  idx text;
BEGIN
  EXECUTE 'CREATE INDEX idx_x ON ' || tbl || ' (' || idx || ')';
END $$;"""
    result = analyze_dynamic_sql(sql)
    assert result.statements == []
    assert len(result.unresolved) == 1
    assert "CREATE INDEX idx_x" in result.unresolved[0]
    assert any("could not be resolved" in note for note in result.notes)

    # Non-DDL dynamic SQL resolves but is not reported as a schema change.
    non_ddl = analyze_dynamic_sql("EXECUTE 'ANALYZE' || ' orders';")
    assert [s.sql for s in non_ddl.statements] == ["ANALYZE orders"]
    other = analyze_dynamic_sql("EXECUTE 'SELECT 1';")
    assert other.statements == [] and other.unresolved == []


def test_else_and_nested_conditions_keep_nearest_guard():
    sql = """DO $$ BEGIN
  IF to_regclass('idx_a') IS NULL THEN
    CREATE INDEX idx_a ON orders (id);
  ELSE
    DROP INDEX idx_a;
  END IF;
END $$;"""
    statements = extract_dynamic_ddl(sql)
    assert [(s.sql, s.conditional) for s in statements] == [
        ("CREATE INDEX idx_a ON orders (id)", "IF to_regclass('idx_a') IS NULL"),
        ("DROP INDEX idx_a", "ELSE"),
    ]

    nested = """DO $$ BEGIN
  IF true THEN
    IF false THEN
      CREATE INDEX idx_nested ON orders (id);
    END IF;
  END IF;
END $$;"""
    nested_statements = extract_dynamic_ddl(nested)
    assert [s.sql for s in nested_statements] == [
        "CREATE INDEX idx_nested ON orders (id)"
    ]
    # The innermost guard is the actionable condition.
    assert nested_statements[0].conditional == "IF false"


def test_literals_comments_and_duplicate_dynamic_statements_are_ignored():
    sql = """
    SELECT 'CREATE INDEX fake ON x (y)' AS msg;
    -- CREATE INDEX comment ON x (y);
    /* DROP INDEX z; */
    DO $$
    BEGIN
      CREATE INDEX idx_dup ON orders (id);
      CREATE INDEX idx_dup ON orders (id);
    END $$;
    """
    result = analyze_dynamic_sql(sql)
    assert [s.sql for s in result.statements] == ["CREATE INDEX idx_dup ON orders (id)"]
    assert result.unresolved == []


def test_parse_migration_text_marks_dynamic_changes_and_builds_catalog():
    sql = """DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'idx_orders_status') THEN
    CREATE INDEX idx_orders_status ON orders (status);
  END IF;
END $$;"""
    parsed, notes = parse_migration_text_with_notes(sql)
    index_changes = [p for p in parsed if p.change.operation == "create_index"]
    assert len(index_changes) == 1
    change = index_changes[0]
    assert change.change.table == "orders"
    assert change.change.index == "idx_orders_status"
    assert set(change.change.columns) == {"status"}
    assert change.dynamic is True
    assert change.conditional and "idx_orders_status" in change.conditional
    assert change.notes
    assert any("Recovered 1 DDL" in note for note in notes)

    catalog = build_catalog([("migrations/001_dynamic.sql", sql)])
    assert "idx_orders_status" in catalog.indexes
    assert catalog.indexes["idx_orders_status"].table == "orders"
    assert catalog.indexes["idx_orders_status"].columns == ["status"]


def test_parse_migration_text_with_notes_surfaces_unresolved_dynamic_sql():
    sql = "DO $$ DECLARE q text; BEGIN EXECUTE 'ALTER TABLE ' || q || ' ADD COLUMN x int'; END $$;"
    parsed, notes = parse_migration_text_with_notes(sql)
    assert not [p for p in parsed if p.change.operation == "alter_table"]
    assert any("unresolved dynamic SQL" in note for note in notes)
    # The convenience parser never raises either.
    assert parse_migration_text(sql) == parsed


def test_analyzer_wires_dynamic_changes_notes_and_lock_risks(tmp_path):
    root = tmp_path / "proj"
    migrations = root / "migrations"
    migrations.mkdir(parents=True)
    migration = migrations / "001_dynamic.sql"
    migration.write_text(
        """DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_indexes WHERE indexname = 'idx_orders_status') THEN
    CREATE INDEX idx_orders_status ON orders (status);
  END IF;
END $$;
""",
        encoding="utf-8",
    )
    sql = "SELECT id FROM orders WHERE status = 'paid'"
    query = Query(
        id="orders_by_status",
        name="orders_by_status",
        sql=sql,
        fingerprint=fingerprint_sql(sql),
        normalized_sql=sql,
    )
    config = Config(project="dynamic-demo")
    config.project_root = str(root)
    config.benchmarks.migrations_dir = "migrations"

    record = analyze_impact(
        config,
        [query],
        changed_migration_files=[migration],
        include_code=False,
        persist=False,
    )
    added = next(c for c in record.changes if c.operation == "index_added")
    assert added.index == "idx_orders_status"
    assert added.details.get("dynamic") is True
    assert "idx_orders_status" in (added.details.get("conditional") or "")
    assert any("migrations/001_dynamic.sql" in note for note in record.dynamic_notes)
    assert record.affected_queries
    assert any(r.risk == "high" for r in record.lock_risks)
    assert any(r.operation == "create_index" for r in record.lock_risks)
    assert record.affected_queries[0].source_references is not None
    assert Path(root, "migrations", "001_dynamic.sql").is_file()
