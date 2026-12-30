"""Tests for static SQL anti-pattern detection."""

from __future__ import annotations

from traceimpact.sql.patterns import analyze_sql_patterns


def codes(sql: str) -> list[str]:
    return [p.code for p in analyze_sql_patterns(sql)]


def test_clean_query_has_no_patterns():
    assert codes("SELECT id, status FROM orders WHERE customer_id = :id LIMIT 10") == []


def test_select_star_is_info():
    patterns = analyze_sql_patterns("SELECT * FROM orders WHERE id = 1")
    (pattern,) = patterns
    assert pattern.code == "select_star"
    assert pattern.severity == "info"
    assert pattern.recommendation


def test_leading_wildcard_like():
    patterns = analyze_sql_patterns("SELECT id FROM products WHERE name ILIKE '%widget%'")
    (pattern,) = patterns
    assert pattern.code == "leading_wildcard_like"
    assert pattern.severity == "warning"
    assert pattern.evidence == {"pattern": "%widget%"}
    assert "pg_trgm" in (pattern.recommendation or "")


def test_prefix_like_is_not_flagged():
    assert "leading_wildcard_like" not in codes("SELECT id FROM products WHERE name LIKE 'widget%'")


def test_function_on_column_in_where():
    patterns = analyze_sql_patterns("SELECT id FROM users WHERE lower(email) = :email")
    (pattern,) = patterns
    assert pattern.code == "function_on_column"
    assert pattern.severity == "warning"
    assert "lower" in pattern.evidence["expression"].lower()


def test_now_in_where_is_not_flagged_as_function_on_column():
    found = codes("SELECT id FROM events WHERE created_at < now()")
    assert "function_on_column" not in found


def test_not_in_subquery():
    found = codes("SELECT id FROM orders WHERE customer_id NOT IN (SELECT id FROM banned)")
    assert "not_in" in found


def test_or_in_where():
    found = codes("SELECT id FROM orders WHERE status = 'paid' OR status = 'shipped'")
    assert "or_in_where" in found


def test_missing_limit_on_order_by():
    found = codes("SELECT id FROM orders ORDER BY created_at DESC")
    assert "missing_limit" in found
    assert "missing_limit" not in codes("SELECT id FROM orders ORDER BY created_at DESC LIMIT 5")


def test_large_offset():
    found = codes("SELECT id FROM orders ORDER BY id OFFSET 5000 LIMIT 20")
    assert "large_offset" in found
    assert "large_offset" not in codes("SELECT id FROM orders ORDER BY id OFFSET 10 LIMIT 20")


def test_order_by_random():
    found = codes("SELECT id FROM orders ORDER BY random() LIMIT 5")
    assert "order_by_random" in found


def test_large_in_list():
    values = ", ".join(str(i) for i in range(150))
    found = codes(f"SELECT id FROM orders WHERE id IN ({values})")
    assert "large_in_list" in found
    assert "large_in_list" not in codes("SELECT id FROM orders WHERE id IN (1, 2, 3)")


def test_subquery_in_where():
    found = codes(
        "SELECT id FROM orders WHERE customer_id IN (SELECT id FROM customers WHERE vip = true)"
    )
    assert "subquery_in_where" in found


def test_repeated_identical_subquery():
    sql = (
        "SELECT id FROM orders WHERE customer_id IN (SELECT id FROM customers WHERE vip = true) "
        "AND status IN (SELECT id FROM customers WHERE vip = true)"
    )
    found = codes(sql)
    assert "repeated_subquery" in found
    assert "subquery_in_where" in found


def test_select_distinct():
    found = codes("SELECT DISTINCT status FROM orders")
    assert found == ["select_distinct"]


def test_unparseable_sql_returns_empty_list():
    assert analyze_sql_patterns("SELECT * FROM (") == []
