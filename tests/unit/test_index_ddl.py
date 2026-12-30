"""Tests for ``CREATE INDEX`` parsing and HypoPG DDL safety validation."""

from __future__ import annotations

import pytest

from traceimpact.adapters.postgres.adapter import _redact_dsn_text
from traceimpact.sql.index_ddl import (
    HYPOPG_SUPPORTED_METHODS,
    parse_index_ddl,
    validate_hypothetical_index_ddl,
)


def test_parse_simple_and_composite_btree_indexes():
    single = parse_index_ddl("CREATE INDEX idx_orders_status ON orders (status);")
    assert single.table == "orders"
    assert single.name == "idx_orders_status"
    assert single.method == "btree"
    assert single.columns == ["status"]
    assert single.expressions == []
    assert single.predicate is None
    assert single.unique is False
    assert single.ddl == "CREATE INDEX idx_orders_status ON orders (status)"

    composite = parse_index_ddl(
        "CREATE UNIQUE INDEX idx ON public.orders USING btree (customer_id, created_at DESC NULLS LAST);"
    )
    assert composite.table == "orders"
    assert composite.method == "btree"
    assert composite.columns == ["customer_id", "created_at"]
    assert composite.unique is True


def test_parse_partial_and_expression_indexes():
    partial = parse_index_ddl(
        "CREATE INDEX idx_paid ON orders (customer_id, created_at) WHERE status = 'paid';"
    )
    assert partial.predicate == "status = 'paid'"
    assert partial.columns == ["customer_id", "created_at"]

    expression = parse_index_ddl(
        "CREATE INDEX idx_lower ON orders (lower(email)) WHERE deleted_at IS NULL;"
    )
    assert expression.columns == ["email"]
    assert expression.expressions == ["LOWER(email)"]
    assert expression.predicate == "deleted_at IS NULL"


@pytest.mark.parametrize("method", sorted(HYPOPG_SUPPORTED_METHODS))
def test_hypopg_supported_methods_validate(method):
    sql = f"CREATE INDEX idx ON events USING {method} (a, b);"
    parsed = validate_hypothetical_index_ddl(sql)
    assert parsed.method == method


@pytest.mark.parametrize("method", ["gin", "gist", "spgist"])
def test_hypopg_rejects_unsupported_access_methods(method):
    with pytest.raises(ValueError, match="does not support"):
        validate_hypothetical_index_ddl(f"CREATE INDEX idx ON events USING {method} (payload);")


@pytest.mark.parametrize(
    "ddl, message",
    [
        ("", "empty"),
        ("SELECT 1;", "CREATE \\[UNIQUE\\] INDEX"),
        ("DROP TABLE orders;", "CREATE \\[UNIQUE\\] INDEX"),
        ("CREATE INDEX idx ON orders (status); DROP TABLE orders;", "exactly one"),
        ("CREATE INDEX CONCURRENTLY idx ON orders (status);", "CONCURRENTLY"),
        ("CREATE INDEX IF NOT EXISTS idx ON orders (status);", "IF NOT EXISTS"),
        ("CREATE INDEX idx ON orders ();", "parse|columns|index"),
        ("CREATE INDEX idx ON orders USING bogus_method (status);", "Unsupported access method"),
    ],
)
def test_parse_rejects_unsafe_or_incomplete_ddl(ddl, message):
    with pytest.raises(ValueError, match=message):
        validate_hypothetical_index_ddl(ddl) if "bogus" in ddl or "USING" in ddl or "CONCURRENTLY" in ddl else parse_index_ddl(ddl)


def test_parse_handles_keyword_and_function_expression_without_injection():
    with pytest.raises(ValueError, match="exactly one"):
        validate_hypothetical_index_ddl("CREATE INDEX idx ON orders (status); SELECT pg_sleep(10);")


def test_redact_dsn_text_hides_url_and_keyword_passwords():
    raw = (
        "connection to postgresql://postgres:super-secret@127.0.0.1:5432/traceimpact failed; "
        "password=another-secret host=localhost"
    )
    redacted = _redact_dsn_text(raw)
    assert "super-secret" not in redacted
    assert "another-secret" not in redacted
    assert "postgres:***@" in redacted
    assert "password=***" in redacted
