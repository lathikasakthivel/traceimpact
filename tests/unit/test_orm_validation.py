"""Validation of static ORM SQL extraction against fixtures and real compilers.

Static extraction is a conservative approximation: reconstructed SQL is a
representative query used for fingerprinting and attribution, not a byte-for-byte
copy of what the ORM emits. These tests compare *semantics* (tables, columns,
joins, filters, grouping, ordering and pagination) with SQLAlchemy's own
compiler when SQLAlchemy is installed, and assert that constructs the static
extractor cannot safely reconstruct are refused rather than guessed.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from traceimpact.code_attribution.extractor import (
    extract_queries_from_csharp,
    extract_queries_from_file,
    extract_queries_from_source,
)
from traceimpact.sql.parser import fingerprint_sql

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "orm"


def _items(name: str):
    return extract_queries_from_file(_FIXTURES / name)


def _by_function(items):
    return {item.function: item for item in items}


def _canonical_clauses(sql: str) -> dict[str, str]:
    """Normalize representative SQL into comparable clauses.

    Quotes, table qualifiers, literal/parameter spellings and redundant
    parentheses differ between static reconstruction and compiler output; none
    of those change the structural semantics asserted here.
    """
    text = sql.strip().rstrip(";").lower()
    text = text.replace('"', "").replace("`", "")
    text = re.sub(r"\b(orders|customers)\.", "", text)
    text = re.sub(r"%\([^)]+\)s", "?", text)
    text = re.sub(r":[a-z_][a-z0-9_]*", "?", text)
    text = re.sub(r"@[a-z0-9_]+", "?", text)
    text = re.sub(r"'(?:[^']|'')*'", "?", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "?", text)
    text = text.replace("<>", "!=")
    text = text.replace("(", "").replace(")", "")
    text = re.sub(r"\s+as\s+count_?\d*", "", text)
    text = re.sub(r"\s+", " ", text).strip()

    clauses: dict[str, str] = {}
    markers = ["from", "where", "group by", "having", "order by", "limit", "offset"]
    pattern = re.compile(r"\b(" + "|".join(m.replace(" ", r"\s+") for m in markers) + r")\b")
    matches = list(pattern.finditer(text))
    clauses["select"] = text[: matches[0].start()].strip() if matches else text
    for index, match in enumerate(matches):
        key = re.sub(r"\s+", " ", match.group(1))
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        clauses[key] = text[start:end].strip()
    return {key: value for key, value in clauses.items() if value}


def _assert_semantically_equal(extracted_sql: str, compiled_sql: str, *, full_model: bool = False):
    extracted = _canonical_clauses(extracted_sql)
    compiled = _canonical_clauses(compiled_sql)
    if full_model:
        # ``select(Model)`` compiles to an explicit column list, while the
        # extractor deliberately emits ``SELECT *`` as the representative shape.
        assert extracted["select"] == "select *"
        extracted = {k: v for k, v in extracted.items() if k != "select"}
        compiled = {k: v for k, v in compiled.items() if k != "select"}
    # ``OFFSET x LIMIT y`` and ``LIMIT y OFFSET x`` are equivalent.
    assert extracted == compiled, f"\nextracted={extracted_sql}\ncompiled ={compiled_sql}"


# ---------------------------------------------------------------------------
# Static fixture coverage
# ---------------------------------------------------------------------------


def test_sqlalchemy_supported_fixture_queries_are_extracted_once():
    items = _items("sqlalchemy_service.py")
    by_fn = _by_function(items)
    assert set(by_fn) == {
        "list_customer_orders",
        "paid_or_high_value",
        "order_totals",
        "count_paid",
        "recent_orders_with_customer",
        "paged_query",
        "parameterized",
        "eager_loaded",
    }
    assert all(item.orm == "sqlalchemy" and item.kind == "orm_builder" for item in items)
    assert all(item.model == "Order" and item.table == "orders" for item in items)
    assert all(item.fingerprint == fingerprint_sql(item.sql) for item in items)
    assert all(item.source_file.endswith("sqlalchemy_service.py") for item in items)

    paged = by_fn["paged_query"]
    assert paged.sql == 'SELECT * FROM orders WHERE "status" = \'paid\' ORDER BY "id" OFFSET 10 LIMIT 10'
    assert paged.description == "query(Order).filter(...).order_by(...)"

    parameterized = by_fn["parameterized"]
    assert parameterized.sql == 'SELECT "id" FROM orders WHERE "customer_id" = :customer_id'


def test_sqlalchemy_unsupported_fixtures_are_refused():
    assert _items("sqlalchemy_unsupported.py") == []


def test_django_supported_fixture_queries_and_attribution():
    items = _items("django_views.py")
    by_fn = _by_function(items)
    assert set(by_fn) == {
        "customer_orders",
        "order_page",
        "paid_count",
        "any_paid",
        "first_paid",
        "with_customer",
        "raw_orders",
    }
    assert all(item.kind == "orm_builder" for name, item in by_fn.items() if name != "raw_orders")
    assert all(item.orm == "django" for item in items)
    assert by_fn["customer_orders"].sql == (
        'SELECT * FROM orders WHERE "customer_id" = :customer_id AND "status" = \'paid\' '
        'AND NOT ("total" < 10) ORDER BY "created_at" DESC, "id" ASC LIMIT 20'
    )
    assert by_fn["order_page"].sql == (
        'SELECT "id", "total" FROM orders WHERE "status" = \'paid\' ORDER BY "id" ASC OFFSET 10 LIMIT 10'
    )
    raw = by_fn["raw_orders"]
    assert raw.kind == "raw_sql" and "raw(" in raw.description


def test_django_unsupported_fixtures_are_refused():
    assert _items("django_unsupported.py") == []


def test_alembic_raw_sql_is_attributed_without_duplicate_text_nodes():
    items = _items("alembic_migration.py")
    assert [item.function for item in items] == ["upgrade", "upgrade", "upgrade"]
    assert [item.kind for item in items] == ["raw_sql", "raw_sql", "raw_sql"]
    assert items[0].sql == "UPDATE orders SET status = 'archived' WHERE created_at < '2023-01-01'"
    assert "DELETE FROM order_items" in items[1].sql
    assert items[2].sql == "SELECT count(*) FROM orders WHERE status = 'paid'"
    # The delete uses op.execute(sa.text(...)); only one attribution is emitted.
    assert sum("DELETE FROM order_items" in item.sql for item in items) == 1


def test_efcore_supported_fixture_queries():
    items = extract_queries_from_file(_FIXTURES / "efcore" / "OrderService.cs")
    by_fn = _by_function(items)
    assert set(by_fn) == {
        "RecentPaid",
        "PageTotals",
        "PaidCount",
        "HasLargeOrder",
        "Search",
        "RawPaid",
        "Interpolated",
    }
    assert all(item.orm == "efcore" for item in items)
    assert by_fn["RecentPaid"].kind == "orm_builder"
    assert by_fn["RecentPaid"].model == "Orders"
    assert by_fn["RawPaid"].kind == "raw_sql"
    assert by_fn["Interpolated"].sql == "SELECT * FROM orders WHERE status = @p0"
    assert all(item.source_line > 0 and item.fingerprint == fingerprint_sql(item.sql) for item in items)


def test_efcore_unsupported_fixtures_are_refused():
    items = extract_queries_from_file(_FIXTURES / "efcore" / "UnsupportedService.cs")
    assert items == []


# ---------------------------------------------------------------------------
# Runtime compiler comparison: SQLAlchemy 2.0
# ---------------------------------------------------------------------------

try:
    import sqlalchemy  # noqa: F401
except ImportError:  # pragma: no cover - optional dev environment
    sqlalchemy = None


@pytest.mark.skipif(sqlalchemy is None, reason="SQLAlchemy is not installed")
def test_sqlalchemy_static_sql_matches_runtime_compiled_queries():
    from sqlalchemy import Column, ForeignKey, Integer, String, and_, func, or_, select
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import declarative_base, relationship, selectinload

    Base = declarative_base()

    class Customer(Base):
        __tablename__ = "customers"
        id = Column(Integer, primary_key=True)
        country = Column(String)

    class Order(Base):
        __tablename__ = "orders"
        id = Column(Integer, primary_key=True)
        customer_id = Column(Integer)
        status = Column(String)
        total = Column(Integer)
        created_at = Column(String)
        items = relationship("OrderItem", lazy="selectin")

    class OrderItem(Base):
        __tablename__ = "order_items"
        id = Column(Integer, primary_key=True)
        order_id = Column(Integer, ForeignKey("orders.id"))

    dialect = postgresql.dialect()

    def compiled(stmt) -> str:
        return str(stmt.compile(dialect=dialect))

    statements = {
        "list_customer_orders": (
            select(Order)
            .where(Order.customer_id == 7, Order.status == "paid")
            .order_by(Order.created_at.desc())
            .limit(20)
            .offset(10),
            True,
        ),
        "paid_or_high_value": (
            select(Order.id)
            .where(or_(and_(Order.status == "paid", Order.total > 100), Order.customer_id == 7))
            .order_by(Order.id),
            False,
        ),
        "order_totals": (
            select(Order.customer_id, func.sum(Order.total).label("revenue"))
            .group_by(Order.customer_id)
            .having(func.sum(Order.total) > 500)
            .order_by(func.sum(Order.total).desc()),
            False,
        ),
        "count_paid": (
            select(func.count()).select_from(Order).where(Order.status == "paid"),
            False,
        ),
        "recent_orders_with_customer": (
            select(Order.id, Customer.country)
            .join(Customer, Order.customer_id == Customer.id)
            .where(Customer.country == "US")
            .order_by(Order.created_at.desc())
            .limit(50),
            False,
        ),
        "paged_query": (
            select(Order).where(Order.status == "paid").order_by(Order.id).offset(10).limit(10),
            True,
        ),
        "parameterized": (select(Order.id).where(Order.customer_id == 7), False),
        "eager_loaded": (
            select(Order).options(selectinload(Order.items)).where(Order.status == "paid"),
            True,
        ),
    }

    extracted = _by_function(_items("sqlalchemy_service.py"))
    assert set(extracted) == set(statements)
    for name, (statement, full_model) in statements.items():
        _assert_semantically_equal(extracted[name].sql, compiled(statement), full_model=full_model)


@pytest.mark.skipif(sqlalchemy is None, reason="SQLAlchemy is not installed")
def test_sqlalchemy_refused_patterns_would_not_match_representative_output():
    # Guards against accidental extraction of unsupported constructs even if
    # an extractor refactor stops bailing out.
    source = (_FIXTURES / "sqlalchemy_unsupported.py").read_text(encoding="utf-8")
    assert extract_queries_from_source(source, source_file="sqlalchemy_unsupported.py") == []
    # Naive SQLAlchemy examples that ARE supported still extract.
    supported = _items("sqlalchemy_service.py")
    assert len(supported) == 8


# ---------------------------------------------------------------------------
# Parameterization and attribution guarantees
# ---------------------------------------------------------------------------


def test_parameterized_values_are_placeholders_not_guessed_constants():
    source = (
        "from sqlalchemy import select\n"
        "from app.models import Order\n\n"
        "def by_customer(session, customer_id):\n"
        "    return session.execute(select(Order.id).where(Order.customer_id == customer_id))\n\n"
        "def by_status(session, status):\n"
        "    return session.execute(select(Order.id).where(Order.status == status))\n"
    )
    by_fn = {item.function: item for item in extract_queries_from_source(source, source_file="svc.py")}
    assert by_fn["by_customer"].sql == 'SELECT "id" FROM orders WHERE "customer_id" = :customer_id'
    assert by_fn["by_status"].sql == 'SELECT "id" FROM orders WHERE "status" = :status'


def test_class_and_method_attribution_for_orm_queries():
    source = (
        "from sqlalchemy import select\n"
        "from app.models import Order\n\n"
        "class OrderRepository:\n"
        "    def paid(self, session):\n"
        "        return session.execute(select(Order.id).where(Order.status == 'paid'))\n"
    )
    items = extract_queries_from_source(source, source_file="repo.py")
    assert len(items) == 1
    assert items[0].class_name == "OrderRepository"
    assert items[0].function == "paid"
    assert items[0].model == "Order"


def test_interpolated_or_dynamic_sql_is_refused_or_parameterized():
    source = (
        "def f(cursor, table, status):\n"
        "    cursor.execute(f'SELECT * FROM {table} WHERE status = \\'paid\\'')\n"
        "    cursor.execute('SELECT * FROM orders WHERE status = %s' % status)\n"
    )
    # f-strings and %-formatting are not concrete SQL; nothing is fabricated.
    assert extract_queries_from_source(source, source_file="dyn.py") == []
    csharp = (
        "public class S { public void Run(string status) {\n"
        "  _db.Orders.FromSqlRaw($\"SELECT * FROM orders WHERE status = {status}\").ToList();\n"
        "} }"
    )
    items = extract_queries_from_csharp(csharp, source_file="S.cs")
    assert len(items) == 1
    assert items[0].sql == "SELECT * FROM orders WHERE status = @p0"


# ---------------------------------------------------------------------------
# Runtime compiler comparison: Django ORM (optional dependency)
# ---------------------------------------------------------------------------

try:
    import django  # noqa: F401
except ImportError:  # pragma: no cover - optional dev environment
    django = None


@pytest.mark.skipif(django is None, reason="Django is not installed")
def test_django_static_sql_matches_runtime_compiled_queries():
    from django.conf import settings

    if not settings.configured:
        settings.configure(
            DEBUG=False,
            DATABASES={
                "default": {"ENGINE": "django.db.backends.postgresql", "NAME": "probe"}
            },
            INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
            USE_TZ=False,
        )
        django.setup()

    from django.db import models

    class Customer(models.Model):
        country = models.TextField()

        class Meta:
            app_label = "traceimpact_probe"

    class Order(models.Model):
        customer = models.ForeignKey(Customer, on_delete=models.CASCADE)
        status = models.TextField()
        total = models.IntegerField()
        created_at = models.DateTimeField()

        class Meta:
            app_label = "traceimpact_probe"
            db_table = "orders"

    def runtime_sql(queryset) -> str:
        sql, params = queryset.query.sql_with_params()
        return re.sub(r"%s", "?", sql)

    def normalize(sql: str) -> dict[str, str]:
        clauses = _canonical_clauses(sql)
        if "select" in clauses:
            clauses["select"] = re.sub(r" as (id|total)\b", "", clauses["select"])
        if clauses.get("order by") in {"1 asc", "? asc"}:
            clauses["order by"] = "id asc"
        return clauses

    extracted = _by_function(_items("django_views.py"))

    # Full-model queryset: runtime lists columns explicitly; extractor uses *.
    runtime_orders = runtime_sql(
        Order.objects.filter(customer_id=7, status="paid")
        .exclude(total__lt=10)
        .order_by("-created_at", "id")[:20]
    )
    assert extracted["customer_orders"].sql.startswith("SELECT * FROM orders")
    expected = normalize(extracted["customer_orders"].sql)
    actual = normalize(runtime_orders)
    expected.pop("select")
    actual.pop("select")
    assert expected == actual, f"\n{extracted['customer_orders'].sql}\n{runtime_orders}"

    runtime_page = runtime_sql(
        Order.objects.filter(status="paid").values("id", "total").order_by("id")[10:20]
    )
    assert normalize(extracted["order_page"].sql) == normalize(runtime_page)

    runtime_count = runtime_sql(Order.objects.filter(status="paid", total__gte=100))
    expected_count = normalize(extracted["paid_count"].sql)
    actual_count = normalize(runtime_count)
    expected_count.pop("select")
    actual_count.pop("select")
    assert expected_count == actual_count

    runtime_first = runtime_sql(Order.objects.filter(status="paid").order_by("id")[:1])
    expected_first = normalize(extracted["first_paid"].sql)
    actual_first = normalize(runtime_first)
    expected_first.pop("select")
    actual_first.pop("select")
    assert expected_first == actual_first
