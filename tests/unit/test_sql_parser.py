"""Tests for SQL splitting, directives, placeholder conversion and fingerprinting."""

from __future__ import annotations

import pytest

from traceimpact.errors import SqlParseError
from traceimpact.sql.parser import (
    extract_comment_qid,
    extract_parameter_names,
    fingerprint_sql,
    normalize_sql,
    split_sql_statements,
    to_psycopg_sql,
    validate_sql,
)
from traceimpact.sql.query_files import load_queries_from_paths, parse_query_text


class TestStatementSplitting:
    def test_semicolons_in_strings_comments_and_dollar_quotes(self):
        text = (
            "SELECT ';' AS a; -- comment ; not a split\n"
            "SELECT 2 /* ; */;\n"
            "SELECT $$ ; $$ AS body;\n"
            "SELECT $tag$ ; $tag$;"
        )
        statements = split_sql_statements(text)
        assert len(statements) == 4
        assert statements[0].sql == "SELECT ';' AS a"
        assert statements[1].sql == "SELECT 2 /* ; */"
        assert "$$ ; $$" in statements[2].sql
        assert "$tag$ ; $tag$" in statements[3].sql

    def test_trailing_statement_without_semicolon(self):
        statements = split_sql_statements("SELECT 1; SELECT 2")
        assert [s.sql for s in statements] == ["SELECT 1", "SELECT 2"]

    def test_empty_and_comment_only_input(self):
        assert split_sql_statements("") == []
        assert split_sql_statements("  \n-- just a comment\n/* block */") == []

    def test_directives_name_description_params_tags(self):
        text = (
            "-- name: order_history\n"
            "-- description: Customer orders\n"
            "-- params: customer_id=1,50,abc\n"
            "-- tag: critical\n"
            "-- tag: team=shop\n"
            "SELECT * FROM orders WHERE customer_id = :customer_id;\n"
        )
        (stmt,) = split_sql_statements(text)
        assert stmt.name == "order_history"
        assert stmt.description == "Customer orders"
        assert stmt.params == [{"customer_id": 1}, {"customer_id": 50}, {"customer_id": "abc"}]
        assert stmt.tags == {"critical": "true", "team": "shop"}
        assert stmt.start_line == 6

    def test_params_json_list_dict_and_scalar(self):
        as_list = parse_query_text(
            "-- name: q\n-- params-json: [{\"id\": 1}, {\"id\": 2}]\nSELECT :id;"
        )[0]
        assert as_list.params == [{"id": 1}, {"id": 2}]

        as_dict = parse_query_text("-- name: q\n-- params-json: {\"id\": 7}\nSELECT :id;")[0]
        assert as_dict.params == [{"id": 7}]

        as_scalar = parse_query_text("-- name: q\n-- params-json: 5\nSELECT :id;")[0]
        assert as_scalar.params == [{"value": 5}]

    def test_invalid_params_json_raises(self):
        with pytest.raises(SqlParseError, match="params-json"):
            parse_query_text("-- name: q\n-- params-json: {broken\nSELECT 1;")

    def test_param_set_and_repeated_param_lines(self):
        text = (
            "-- name: q\n"
            "-- param-set: status=paid, limit=10\n"
            "-- param-set: status=shipped, limit=20\n"
            "SELECT :status LIMIT :limit;"
        )
        query = parse_query_text(text)[0]
        assert query.params == [
            {"status": "paid", "limit": 10},
            {"status": "shipped", "limit": 20},
        ]

        repeated = parse_query_text("-- name: q\n-- param: a=1\n-- param: b=true\nSELECT :a, :b;")[0]
        assert repeated.params == [{"a": 1, "b": True}]

    def test_coercion_booleans_null_floats_and_quotes(self):
        query = parse_query_text(
            "-- name: q\n-- param-set: a=true, b=FALSE, c=null, d=1.5, e=\"hello world\", f='x'\n"
            "SELECT :a, :b, :c, :d, :e, :f;"
        )[0]
        assert query.params == [{"a": True, "b": False, "c": None, "d": 1.5, "e": "hello world", "f": "x"}]


class TestPlaceholders:
    SQL = (
        "SELECT interval '30 days', o.created_at::date, /* :x */ o.id "
        "FROM orders o WHERE o.name LIKE '%widget%' AND o.id = :id -- :y"
    )

    def test_to_psycopg_sql_only_rewrites_code_placeholders(self):
        converted = to_psycopg_sql(self.SQL)
        assert "interval '30 days'" in converted
        assert "LIKE '%widget%'" in converted
        assert "/* :x */" in converted
        assert "-- :y" in converted
        assert "o.created_at::date" in converted
        assert "o.id = %(id)s" in converted

    def test_extract_parameter_names_ignores_literals_comments_and_casts(self):
        names = extract_parameter_names(
            "SELECT ':not', o.created_at::date FROM t "
            "WHERE a = :a AND b = :b AND c = :a /* :comment */"
        )
        assert names == ["a", "b"]

    def test_to_psycopg_sql_idempotent_for_named_params(self):
        once = to_psycopg_sql("SELECT :a, :b")
        assert once == "SELECT %(a)s, %(b)s"
        assert extract_parameter_names(once) == []


class TestNormalisationAndFingerprinting:
    QUERIES = [
        "SELECT o.id FROM orders o WHERE o.customer_id = 250 ORDER BY o.created_at DESC LIMIT 20",
        "SELECT o.id FROM orders o WHERE o.customer_id = :customer_id ORDER BY o.created_at DESC LIMIT 20",
        "SELECT o.id FROM orders o WHERE o.customer_id = %(customer_id)s ORDER BY o.created_at DESC LIMIT 20",
        "SELECT o.id FROM orders o WHERE o.customer_id = %s ORDER BY o.created_at DESC LIMIT 20",
        "SELECT o.id FROM orders o WHERE o.customer_id = $1 ORDER BY o.created_at DESC LIMIT 20",
    ]

    def test_literals_named_and_positional_placeholders_share_a_fingerprint(self):
        fingerprints = {fingerprint_sql(q) for q in self.QUERIES}
        assert len(fingerprints) == 1

    def test_fingerprint_is_stable_16_hex_chars(self):
        fp = fingerprint_sql(self.QUERIES[0])
        assert len(fp) == 16
        assert all(c in "0123456789abcdef" for c in fp)
        assert fp == fingerprint_sql(self.QUERIES[0])

    def test_fingerprint_ignores_comments_and_whitespace(self):
        plain = "SELECT id FROM orders WHERE status = 'paid'"
        tagged = "/* traceimpact:qid=orders_by_status */\nSELECT  id\nFROM orders\nWHERE status = 'shipped'"
        assert fingerprint_sql(plain) == fingerprint_sql(tagged)

    def test_fingerprint_differs_for_different_structure(self):
        a = "SELECT id FROM orders WHERE status = 'paid'"
        b = "SELECT id FROM orders WHERE status = 'paid' ORDER BY created_at"
        assert fingerprint_sql(a) != fingerprint_sql(b)

    def test_normalize_sql_canonical_form(self):
        normalized = normalize_sql("select id from orders where id = 5 and name = 'x'")
        assert "%s" in normalized
        assert "5" not in normalized
        assert "'x'" not in normalized
        assert "SELECT" in normalized

    def test_normalize_falls_back_on_unparseable_sql(self):
        # Unterminated string: sqlglot may fail, fallback must still produce something stable.
        normalized = normalize_sql("SELECT 'unterminated FROM t WHERE id = 5")
        assert isinstance(normalized, str) and normalized

    def test_extract_comment_qid(self):
        assert extract_comment_qid("/* traceimpact:qid=order-history */ SELECT 1") == "order-history"
        assert extract_comment_qid("/* TRACEIMPACT:QID=abc */ SELECT 1") == "abc"
        assert extract_comment_qid("SELECT 1") is None

    def test_validate_sql(self):
        validate_sql("SELECT 1")
        with pytest.raises(SqlParseError):
            validate_sql("SELECT * FROM (")


class TestQueryFiles:
    def test_parse_query_text_ids_names_and_duplicates(self):
        text = (
            "-- name: report\nSELECT 1;\n"
            "-- name: report\nSELECT 2;\n"
            "/* traceimpact:qid=custom */\nSELECT 3;\n"
            "SELECT 4;"
        )
        queries = parse_query_text(text, source_file="q.sql")
        assert [q.id for q in queries] == ["report", "report_2", "custom", "query_4"]
        assert [q.name for q in queries] == ["report", "report_2", "query_3", "query_4"]
        assert all(q.source_file == "q.sql" for q in queries)
        assert all(q.fingerprint for q in queries)
        assert all(q.normalized_sql for q in queries)

    def test_parameter_names_populated(self):
        query = parse_query_text("-- name: q\nSELECT * FROM t WHERE a = :a AND b = :b;")[0]
        assert query.parameter_names == ["a", "b"]
        assert query.param_combinations() == [{}]

    def test_load_queries_from_directory_recursively(self, tmp_path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "a.sql").write_text("-- name: a\nSELECT 1;", encoding="utf-8")
        (tmp_path / "sub" / "b.sql").write_text("-- name: b\nSELECT 2;", encoding="utf-8")
        (tmp_path / "notes.txt").write_text("SELECT 3;", encoding="utf-8")

        queries = load_queries_from_paths([tmp_path])
        assert [q.id for q in queries] == ["a", "b"]

        single = load_queries_from_paths([tmp_path / "a.sql"])
        assert [q.id for q in single] == ["a"]

    def test_load_queries_missing_path_raises(self, tmp_path):
        with pytest.raises(SqlParseError, match="Query path not found"):
            load_queries_from_paths([tmp_path / "missing.sql"])
