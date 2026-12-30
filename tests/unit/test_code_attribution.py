"""Tests for code-to-query extraction and mapping."""

from __future__ import annotations

import textwrap

from traceimpact.code_attribution.extractor import (
    _call_name,
    _camel_to_snake,
    _looks_like_sql,
    extract_queries_from_file,
    extract_queries_from_source,
    extract_queries_from_tree,
)
from traceimpact.code_attribution.mapper import (
    attribute_changes,
    extract_code_queries,
    map_queries_to_code,
    parse_unified_diff,
    strip_qid,
    tag_sql,
)
from traceimpact.sql.parser import fingerprint_sql
from traceimpact.sql.query_files import parse_query_text


SAMPLE = textwrap.dedent(
    '''
    import sqlalchemy
    from sqlalchemy import text

    class OrderRepository:
        """Repository with several SQL access patterns."""

        def order_history(self, conn, customer_id):
            return conn.execute(
                """
                /* traceimpact:qid=order_history */
                SELECT o.id, o.total
                FROM orders o
                WHERE o.customer_id = :customer_id
                ORDER BY o.created_at DESC
                LIMIT 20
                """,
                {"customer_id": customer_id},
            )

        def inline_fetch(self, customer_id):
            return self._fetch(
                "SELECT id, status FROM orders WHERE customer_id = %(customer_id)s LIMIT 5",
                {"customer_id": customer_id},
            )

        def via_text(self, session):
            return session.execute(text("SELECT id FROM products WHERE name ILIKE '%widget%'"))

        def via_raw(self):
            return Order.objects.raw("SELECT * FROM orders WHERE status = 'paid'")

        def via_query(self, session):
            return session.query(Order).filter(Order.id == 1)

        def not_sql(self):
            return self._message("Select a plan from the menu")
    '''
)


def test_extracts_all_supported_patterns():
    extracted = extract_queries_from_source(SAMPLE, source_file="repo.py")

    by_function = {item.function: item for item in extracted}
    assert set(by_function) >= {"order_history", "inline_fetch", "via_text", "via_raw", "via_query"}

    history = by_function["order_history"]
    assert history.kind == "raw_sql"
    assert history.comment_qid == "order_history"
    assert history.class_name == "OrderRepository"
    assert history.language == "python"
    assert history.source_file == "repo.py"
    assert history.id == f"repo.py:{history.source_line}"
    assert history.fingerprint == fingerprint_sql(
        "SELECT o.id, o.total FROM orders o WHERE o.customer_id = :customer_id ORDER BY o.created_at DESC LIMIT 20"
    )
    assert history.description == "conn.execute(...)"
    assert "ORDER BY o.created_at DESC" in history.sql

    inline = by_function["inline_fetch"]
    assert inline.kind == "raw_sql"
    assert inline.orm is None
    assert inline.comment_qid is None
    assert inline.description == "self._fetch(...)"
    assert "WHERE customer_id = %(customer_id)s" in inline.sql

    via_text = by_function["via_text"]
    assert via_text.orm == "sqlalchemy"
    assert "ILIKE" in via_text.sql

    via_raw = by_function["via_raw"]
    assert via_raw.orm == "django"
    assert via_raw.model == "Order"
    assert via_raw.table == "order"
    assert via_raw.description == "objects.raw(...)"

    via_query = by_function["via_query"]
    assert via_query.kind == "orm_builder"
    assert via_query.orm == "sqlalchemy"
    assert via_query.model == "Order"
    assert via_query.table == "orders"
    assert via_query.sql == 'SELECT * FROM orders WHERE "id" = 1'
    assert via_query.fingerprint == fingerprint_sql('SELECT * FROM orders WHERE "id" = 1')

    # Prose that merely starts with a SQL verb is not extracted.
    assert "not_sql" not in by_function


def test_fstring_sql_is_skipped():
    source = 'def f(conn, x):\n    return conn.execute(f"SELECT * FROM orders WHERE id = {x}")\n'
    assert extract_queries_from_source(source) == []


def test_nearby_qid_comment_is_attached():
    source = textwrap.dedent(
        """
        def f(conn):
            # traceimpact:qid=nearby_q
            return conn.execute("SELECT id FROM orders WHERE status = 'paid'")
        """
    )
    (item,) = extract_queries_from_source(source)
    assert item.comment_qid == "nearby_q"


def test_sql_keyword_argument_is_detected():
    source = 'def f(cursor):\n    return cursor.execute(sql="SELECT id FROM orders WHERE status = \'paid\'")\n'
    (item,) = extract_queries_from_source(source)
    assert "FROM orders" in item.sql


def test_execute_text_wrapper_is_extracted_once():
    source = 'def f(session):\n    return session.execute(text("SELECT id FROM orders WHERE status = \'paid\'"))\n'
    extracted = extract_queries_from_source(source)
    assert len(extracted) == 1
    assert extracted[0].orm == "sqlalchemy"
    assert "SELECT id FROM orders" in extracted[0].sql


def test_syntax_error_and_empty_source_return_no_results():
    assert extract_queries_from_source("def broken(:\n    pass\n") == []
    assert extract_queries_from_source("") == []
    assert extract_queries_from_source("x = 1 + 2\n") == []


def test_helpers():
    assert _camel_to_snake("OrderItem") == "order_item"
    assert _camel_to_snake("HTTPRequest") == "http_request"
    assert _camel_to_snake("Order") == "order"
    assert _looks_like_sql("SELECT id FROM orders WHERE id = 1") is True
    assert _looks_like_sql("Select a plan from the menu") is False
    assert _looks_like_sql("short") is False
    assert _looks_like_sql("SELECT 1", require_structure=False) is True
    assert _looks_like_sql("Select a plan from the menu", require_structure=False) is True
    import ast

    assert _call_name(ast.parse("a.b.c()", mode="eval").body.func) == "a.b.c"
    assert _call_name(ast.parse("f()", mode="eval").body.func) == "f"


def test_extract_from_tree_skips_excluded_dirs_and_other_languages(tmp_path):
    (tmp_path / "app.py").write_text(
        'def f(conn):\n    return conn.execute("SELECT id FROM orders WHERE id = 1")\n', encoding="utf-8"
    )
    (tmp_path / "notes.txt").write_text("SELECT 1;", encoding="utf-8")
    excluded = tmp_path / "node_modules"
    excluded.mkdir()
    (excluded / "lib.py").write_text(
        'def g(conn):\n    return conn.execute("SELECT id FROM products WHERE id = 2")\n', encoding="utf-8"
    )
    nested = tmp_path / "pkg"
    nested.mkdir()
    (nested / "repo.py").write_text(
        'def h(conn):\n    return conn.execute("SELECT id FROM customers WHERE id = 3")\n', encoding="utf-8"
    )

    results = extract_queries_from_tree([tmp_path])
    files = {item.source_file for item in results}
    assert len(results) == 2
    assert any(f.endswith("app.py") for f in files)
    assert any(f.endswith("repo.py") for f in files)
    assert not any("node_modules" in f for f in files)

    assert extract_queries_from_tree([tmp_path], languages=["javascript"]) == []
    single = extract_queries_from_file(tmp_path / "app.py")
    assert len(single) == 1
    assert extract_queries_from_file(tmp_path / "missing.py") == []


class TestMapper:
    def test_tag_sql_and_strip_qid(self):
        sql = "SELECT id FROM orders WHERE id = 1"
        tagged = tag_sql(sql, "order_history")
        assert tagged == "/* traceimpact:qid=order_history */\nSELECT id FROM orders WHERE id = 1"
        assert strip_qid(tagged).strip() == sql
        assert tag_sql(tagged, "other") == "/* traceimpact:qid=other */\nSELECT id FROM orders WHERE id = 1"

    def test_tag_sql_keeps_leading_line_comments(self):
        sql = "-- name: q\nSELECT 1"
        tagged = tag_sql(sql, "q")
        assert tagged == "-- name: q\n/* traceimpact:qid=q */\nSELECT 1"
        assert strip_qid(tagged) == "-- name: q\nSELECT 1"

    def test_tag_sql_rejects_invalid_ids(self):
        import pytest

        with pytest.raises(ValueError):
            tag_sql("SELECT 1", "bad id; DROP TABLE x")

    def test_map_by_qid_and_fingerprint_and_none(self):
        queries = parse_query_text(
            "-- name: order_history\nSELECT o.id FROM orders o WHERE o.customer_id = :customer_id;\n"
            "-- name: product_search\nSELECT id FROM products WHERE name ILIKE '%widget%';\n"
            "-- name: unmapped\nSELECT 1;\n"
        )
        extracted = extract_queries_from_source(SAMPLE, source_file="repo.py")
        links = map_queries_to_code(queries, extracted)

        assert set(links) == {"order_history", "product_search", "unmapped"}
        assert links["order_history"].match_type == "qid"
        assert links["order_history"].extracted[0].function == "order_history"

        # product_search matches by fingerprint even though the code has no qid tag.
        assert links["product_search"].match_type == "fingerprint"
        assert links["product_search"].extracted[0].function == "via_text"

        assert links["unmapped"].match_type == "none"
        assert links["unmapped"].extracted == []

    def test_fingerprint_match_works_for_literal_code_and_named_query(self):
        query = parse_query_text(
            "-- name: q\nSELECT id, status FROM orders WHERE customer_id = :customer_id LIMIT 5;"
        )[0]
        extracted = extract_queries_from_source(SAMPLE, source_file="repo.py")
        links = map_queries_to_code([query], extracted)
        assert links["q"].match_type == "fingerprint"
        assert links["q"].extracted[0].function == "inline_fetch"

    def test_extract_code_queries_delegates(self, tmp_path):
        (tmp_path / "m.py").write_text(
            'def f(c):\n    return c.execute("SELECT id FROM orders WHERE id = 1")\n', encoding="utf-8"
        )
        results = extract_code_queries([tmp_path])
        assert len(results) == 1

    def test_parse_unified_diff(self):
        diff = textwrap.dedent(
            """\
            diff --git a/app.py b/app.py
            index 111..222 100644
            --- a/app.py
            +++ b/app.py
            @@ -1,3 +1,4 @@
             import x
            -old line
            +new line
            +another added
             context
            diff --git a/queries.sql b/queries.sql
            --- a/queries.sql
            +++ b/queries.sql
            @@ -1 +1 @@
            -SELECT 1;
            +SELECT 2;
            """
        )
        files = parse_unified_diff(diff)
        assert set(files) == {"app.py", "queries.sql"}
        assert files["app.py"].added_lines == ["new line", "another added"]
        assert files["app.py"].removed_lines == ["old line"]
        assert files["queries.sql"].added_lines == ["SELECT 2;"]
        assert files["queries.sql"].removed_lines == ["SELECT 1;"]

    def test_attribute_changes_matches_changed_files_to_queries(self):
        queries = parse_query_text(
            "-- name: order_history\nSELECT o.id FROM orders o WHERE o.customer_id = :customer_id;"
        )
        extracted = extract_queries_from_source(SAMPLE, source_file="repo.py")
        links = map_queries_to_code(queries, extracted)

        result = attribute_changes(links, changed=["repo.py", "README.md"])
        assert result.changed_files == ["repo.py", "README.md"]
        assert result.query_changes == {"order_history": ["repo.py"]}

        unrelated = attribute_changes(links, changed=["other.py"])
        assert unrelated.query_changes == {}

        # Paths are normalised (leading ./ and backslashes) before comparison.
        weird = attribute_changes(links, changed=["./repo.py"], project_root=None)
        assert weird.query_changes == {"order_history": ["repo.py"]}
