"""Tests for ORM builder reconstruction (SQLAlchemy, Django, EF Core) and discovery."""

from __future__ import annotations

import textwrap

from traceimpact.code_attribution.extractor import (
    extract_queries_from_csharp,
    extract_queries_from_source,
)
from traceimpact.discovery import discover_project, generate_config_yaml
from traceimpact.sql.parser import fingerprint_sql


def _by_function(source: str, filename: str = "app.py"):
    return {item.function: item for item in extract_queries_from_source(source, source_file=filename)}


# ---------------------------------------------------------------------------
# Python: SQLAlchemy
# ---------------------------------------------------------------------------

SQLALCHEMY_SOURCE = textwrap.dedent(
    '''
    from sqlalchemy import select, func
    from app.models import Order, Customer

    def recent(session, cid):
        return (
            session.query(Order)
            .filter(Order.customer_id == cid, Order.status == "paid")
            .order_by(Order.created_at.desc())
            .limit(20)
            .all()
        )

    def totals(session, cid):
        return session.execute(
            select(Order.id, Order.total)
            .where(Order.customer_id == cid)
            .where(Order.total > 100)
            .order_by(Order.created_at.desc())
            .limit(5)
        )

    def joined(session):
        return session.execute(
            select(Order.id, Order.name)
            .join(Customer, Order.customer_id == Customer.id)
            .where(Customer.country == "US")
        )

    def predicates(session):
        return session.execute(
            select(Order.id)
            .where(Order.status.in_(["paid", "open"]))
            .where(Order.deleted_at.is_(None))
            .where(Order.name.ilike("%widget%"))
            .distinct()
        )
    '''
)


def test_sqlalchemy_query_chain_reconstructs_representative_sql():
    items = _by_function(SQLALCHEMY_SOURCE)
    recent = items["recent"]
    assert recent.kind == "orm_builder"
    assert recent.orm == "sqlalchemy"
    assert recent.model == "Order"
    assert recent.table == "orders"
    assert recent.sql == (
        'SELECT * FROM orders WHERE "customer_id" = :cid AND "status" = \'paid\' '
        'ORDER BY "created_at" DESC LIMIT 20'
    )
    assert recent.description == "query(Order).filter(...).order_by(...).limit(...).all(...)"
    assert recent.fingerprint == fingerprint_sql(recent.sql)


def test_sqlalchemy_select_with_projection_and_chained_where():
    item = _by_function(SQLALCHEMY_SOURCE)["totals"]
    assert item.kind == "orm_builder"
    assert item.orm == "sqlalchemy"
    assert item.sql == (
        'SELECT "id", "total" FROM orders WHERE "customer_id" = :cid AND "total" > 100 '
        'ORDER BY "created_at" DESC LIMIT 5'
    )
    assert item.description == "select(Order).where(...).where(...).order_by(...).limit(...)"


def test_sqlalchemy_join_requires_translatable_on_clause():
    item = _by_function(SQLALCHEMY_SOURCE)["joined"]
    assert item.orm == "sqlalchemy"
    assert item.sql == (
        'SELECT "id", "name" FROM orders JOIN customers ON "customer_id" = "id" '
        'WHERE "country" = \'US\''
    )
    assert "JOIN customers ON" in item.sql


def test_sqlalchemy_predicates_in_isnull_ilike_distinct():
    item = _by_function(SQLALCHEMY_SOURCE)["predicates"]
    assert item.sql == (
        'SELECT DISTINCT "id" FROM orders WHERE "status" IN (\'paid\', \'open\') '
        'AND "deleted_at" IS NULL AND "name" ILIKE \'%widget%\''
    )


def test_sqlalchemy_untranslatable_chains_are_refused_not_widened():
    source = textwrap.dedent(
        """
        from sqlalchemy import select, func

        def unresolved_filter(session):
            return session.query(Order).filter(func.lower(Order.status) == "paid")

        def unresolved_where(session):
            return select(Order.id).where(func.lower(Order.status) == "paid")

        def unresolved_projection(session):
            return select(Order.id, func.nullif(Order.status, "x"))

        def unresolved_order(session):
            return session.query(Order).order_by(func.random())

        def unresolved_limit(session):
            return session.query(Order).limit(some_limit)

        def unresolved_join(session):
            return select(Order.id).join(Customer)

        def unresolved_distinct(session):
            return session.query(Order).distinct(Order.status)
        """
    )
    assert extract_queries_from_source(source, source_file="app.py") == []


# ---------------------------------------------------------------------------
# Python: Django
# ---------------------------------------------------------------------------

DJANGO_SOURCE = textwrap.dedent(
    """
    from django.db.models import Q

    def django_recent():
        return (
            Order.objects.filter(status="paid", total__gt=100)
            .exclude(customer_id=3)
            .order_by("-created_at")[:10]
        )

    def django_values():
        return Order.objects.filter(status="paid").values("id", "total").order_by("id")

    def django_values_list():
        return Order.objects.filter(status="paid").values_list("id", flat=True)

    def django_count():
        return Order.objects.filter(status="paid").count()

    def django_first():
        return Order.objects.filter(status="paid").first()

    def django_related():
        return Order.objects.select_related("customer").filter(status="paid")

    def django_lookups():
        return (
            Order.objects.filter(status__isnull=False)
            .filter(total__in=[1, 2])
            .filter(name__icontains="wid")
            .filter(created_at__range=["2024-01-01", "2024-02-01"])
            .filter(status__iexact="PAID")
            .filter(kind__regex="^a.*")
        )

    def django_distinct():
        return Order.objects.filter(status="paid").distinct()

    def django_exists():
        return Order.objects.filter(status="paid").exists()

    def django_none():
        return Order.objects.none()
    """
)


def test_django_queryset_filters_excludes_ordering_and_slicing():
    item = _by_function(DJANGO_SOURCE)["django_recent"]
    assert item.kind == "orm_builder"
    assert item.orm == "django"
    assert item.model == "Order"
    assert item.table == "orders"
    assert item.sql == (
        'SELECT * FROM orders WHERE "status" = \'paid\' AND "total" > 100 '
        'AND NOT ("customer_id" = 3) ORDER BY "created_at" DESC LIMIT 10'
    )
    assert item.description == "Order.objects.filter.exclude.order_by(...)"
    assert item.fingerprint == fingerprint_sql(item.sql)


def test_django_terminals_and_projections():
    items = _by_function(DJANGO_SOURCE)
    assert items["django_values"].sql == (
        'SELECT "id", "total" FROM orders WHERE "status" = \'paid\' ORDER BY "id" ASC'
    )
    assert items["django_values_list"].sql == 'SELECT "id" FROM orders WHERE "status" = \'paid\''
    assert items["django_count"].sql == 'SELECT COUNT(*) FROM orders WHERE "status" = \'paid\''
    assert items["django_first"].sql == (
        'SELECT * FROM orders WHERE "status" = \'paid\' ORDER BY "id" ASC LIMIT 1'
    )
    assert items["django_related"].sql == 'SELECT * FROM orders WHERE "status" = \'paid\''
    assert items["django_distinct"].sql == 'SELECT DISTINCT * FROM orders WHERE "status" = \'paid\''
    assert items["django_exists"].sql == (
        'SELECT 1 FROM orders WHERE "status" = \'paid\' LIMIT 1'
    )
    assert items["django_none"].sql == "SELECT * FROM orders WHERE FALSE"


def test_django_lookup_translation():
    sql = _by_function(DJANGO_SOURCE)["django_lookups"].sql
    assert '"status" IS NOT NULL' in sql
    assert '"total" IN (1, 2)' in sql
    assert '"name" ILIKE \'%wid%\'' in sql
    assert '"created_at" BETWEEN \'2024-01-01\' AND \'2024-02-01\'' in sql
    assert 'LOWER("status") = LOWER(\'PAID\')' in sql
    assert '"kind" ~ \'^a.*\'' in sql


def test_django_unresolved_chains_are_refused_not_approximated():
    source = textwrap.dedent(
        """
        from django.db.models import Q

        def positional_q():
            return Order.objects.values("id").filter(Q(status="paid"))

        def relation_traversal():
            return Order.objects.filter(customer__country="US")

        def relation_double_lookup():
            return Order.objects.filter(customer__name__icontains="acme")

        def unknown_lookup():
            return Order.objects.filter(status__weird="x")

        def random_order():
            return Order.objects.filter(status="paid").order_by("?")

        def unsupported_method():
            return Order.objects.filter(status="paid").annotate(total_count=Count("id"))

        def distinct_on_fields():
            return Order.objects.filter(status="paid").distinct("customer_id")

        def positional_filter_arg():
            return Order.objects.filter(Q(status="paid"))
        """
    )
    assert extract_queries_from_source(source, source_file="app.py") == []


# ---------------------------------------------------------------------------
# C# / EF Core
# ---------------------------------------------------------------------------

CSHARP_SOURCE = r'''
using Microsoft.EntityFrameworkCore;

public class OrderService {
    private readonly AppDbContext _db;

    public Task<List<Order>> Recent(int customerId) {
        return _db.Orders
            .Where(o => o.CustomerId == customerId && o.Status == "paid")
            .OrderByDescending(o => o.CreatedAt)
            .Take(20)
            .ToListAsync();
    }

    public Task<List<object>> Projection() {
        return _db.Orders.Where(o => o.Total > 100).Select(o => new { o.Id, o.Total }).ToListAsync();
    }

    public Task<object> RawInterpolated(string status) {
        return _db.Orders.FromSqlInterpolated($"SELECT * FROM orders WHERE status = {status}").ToListAsync();
    }

    public List<Order> Raw() {
        return _db.Orders.FromSqlRaw("SELECT id, status FROM orders WHERE customer_id = 5").ToList();
    }

    public int CountPaid() {
        return _db.Orders.Count(o => o.Status == "paid");
    }

    public bool AnyBig() {
        return _db.Orders.Any(o => o.Total > 100 && o.Status != "cancelled");
    }

    public Order? FirstNew() {
        return _db.Orders.OrderByDescending(o => o.Id).FirstOrDefault();
    }

    public Order? FindIt() {
        return _db.Orders.Find(42);
    }

    public List<Order> Paged() {
        return _db.Orders.AsNoTracking()
            .Where(c => c.Name.StartsWith("A") && c.Status == "paid")
            .Skip(5)
            .Take(10)
            .ToList();
    }

    public List<Order> Special() {
        return _db.Orders
            .Where(c => c.DeletedAt == null
                && c.CreatedAt >= DateTime.UtcNow
                && c.Name.EndsWith("x")
                && c.Status.Equals("open"))
            .ToList();
    }

    public List<Order> WithInclude() {
        return _db.Orders.Include(o => o.Customer).Where(o => o.Status == "paid").ToList();
    }

    public List<Order> GroupedOr() {
        return _db.Orders
            .Where(o => o.Status == "paid" || o.Total > 100)
            .Where(o => o.CustomerId == 3)
            .ToList();
    }
}
'''


def _by_line(source: str, filename: str = "OrderService.cs"):
    return {item.source_line: item for item in extract_queries_from_csharp(source, source_file=filename)}


def test_csharp_efcore_chain_reconstruction():
    items = list(extract_queries_from_csharp(CSHARP_SOURCE, source_file="OrderService.cs"))
    recent = next(item for item in items if "OrderByDescending(...).Take(...).ToListAsync(...)" in item.description)
    assert recent.kind == "orm_builder"
    assert recent.orm == "efcore"
    assert recent.language == "csharp"
    assert recent.model == "Orders"
    assert recent.table == "Orders"
    assert recent.class_name == "OrderService"
    assert recent.sql == (
        'SELECT * FROM "Orders" WHERE "CustomerId" = customerId AND "Status" = \'paid\' '
        'ORDER BY "CreatedAt" DESC LIMIT 20'
    )
    assert recent.fingerprint == fingerprint_sql(recent.sql)
    assert recent.description.startswith("_db.Orders.Where(...)")


def test_csharp_efcore_projection_terminals_and_helpers():
    items = list(extract_queries_from_csharp(CSHARP_SOURCE, source_file="OrderService.cs"))
    by_desc = {item.description: item for item in items}
    assert any(item.sql == 'SELECT "Id", "Total" FROM "Orders" WHERE "Total" > 100' for item in items)
    assert any(item.sql == 'SELECT COUNT(*) FROM "Orders" WHERE "Status" = \'paid\'' for item in items)
    assert any(
        item.sql == 'SELECT 1 FROM "Orders" WHERE "Total" > 100 AND "Status" <> \'cancelled\' LIMIT 1'
        for item in items
    )
    assert any(item.sql == 'SELECT * FROM "Orders" ORDER BY "Id" DESC LIMIT 1' for item in items)
    assert any(item.sql == 'SELECT * FROM "Orders" WHERE "Id" = 42 LIMIT 1' for item in items)
    assert any(
        item.sql
        == 'SELECT * FROM "Orders" WHERE "Name" LIKE \'A%\' AND "Status" = \'paid\' OFFSET 5 LIMIT 10'
        for item in items
    )
    assert any(
        item.sql
        == 'SELECT * FROM "Orders" WHERE "Status" = \'paid\' AND "CustomerId" = 3'
        for item in items
    ) is False
    assert any(
        item.sql
        == 'SELECT * FROM "Orders" WHERE ("Status" = \'paid\' OR "Total" > 100) AND "CustomerId" = 3'
        for item in items
    )
    # Include(...) is ignored but does not erase the query.
    assert any(
        item.sql == 'SELECT * FROM "Orders" WHERE "Status" = \'paid\''
        and ".Include(...)" in item.description
        for item in items
    )
    # String/null/DateTime predicates translate to SQL.
    special = next(item for item in items if '"DeletedAt" IS NULL' in item.sql)
    assert special.sql == (
        'SELECT * FROM "Orders" WHERE "DeletedAt" IS NULL AND "CreatedAt" >= NOW() '
        'AND "Name" LIKE \'%x\' AND "Status" = \'open\''
    )
    assert by_desc  # non-empty sanity check


def test_csharp_efcore_raw_and_interpolated_sql():
    items = list(extract_queries_from_csharp(CSHARP_SOURCE, source_file="OrderService.cs"))
    raw_items = [item for item in items if item.kind == "raw_sql"]
    assert {item.description for item in raw_items} == {"FromSqlInterpolated(...)", "FromSqlRaw(...)"}
    interpolated = next(item for item in raw_items if item.description == "FromSqlInterpolated(...)")
    assert interpolated.sql == "SELECT * FROM orders WHERE status = @p0"
    assert interpolated.orm == "efcore"
    assert interpolated.model is None and interpolated.table is None
    raw = next(item for item in raw_items if item.description == "FromSqlRaw(...)")
    assert raw.sql == "SELECT id, status FROM orders WHERE customer_id = 5"
    # Raw SQL is recorded once, not also as an orm_builder chain.
    assert sum(1 for item in items if "orders WHERE customer_id = 5" in item.sql) == 1


def test_csharp_efcore_refuses_untranslatable_chains_and_predicates():
    source = r'''
using Microsoft.EntityFrameworkCore;

public class BadService {
    private readonly AppDbContext _db;

    public List<Order> NonLiteralContains(string term) {
        return _db.Orders.Where(o => o.Name.Contains(term)).ToList();
    }

    public List<Order> HelperCall() {
        return _db.Orders.Where(o => GetStatus(o.Id) == "paid").ToList();
    }

    public List<Order> LowerCase() {
        return _db.Orders.Where(o => o.Name.ToLower() == "x").ToList();
    }

    public List<Order> OpaquePredicate(Func<Order, bool> predicate) {
        return _db.Orders.Where(predicate).ToList();
    }

    public List<Order> OpaqueProjection(Func<Order, object> selector) {
        return _db.Orders.Select(selector).ToList();
    }

    public List<Order> OpaqueOrder(Func<Order, object> key) {
        return _db.Orders.OrderBy(key).ToList();
    }

    public List<Order> OpaquePage(int n) {
        return _db.Orders.Take(n).ToList();
    }

    public List<Order> OpaqueFind(string id) {
        return new List<Order> { _db.Orders.Find(id) };
    }

    public List<Order> NonEfHelper() {
        return helper.Things.Where(o => o.Id > 1).ToList();
    }

    public List<Order> InterpolatedWhere(string status) {
        return _db.Orders.Where(o => o.Status == $"{status}").ToList();
    }
}
'''
    extracted = extract_queries_from_csharp(source, source_file="BadService.cs")
    assert extracted == []


def test_csharp_without_ef_hint_is_not_scanned():
    source = r'''
public class Plain {
    public List<Order> Query() {
        return _db.Orders.Where(o => o.Id > 1).ToList();
    }
}
'''
    # No EF hint anywhere in the file: scanning is skipped entirely.
    assert extract_queries_from_csharp(source, source_file="Plain.cs") == []


# ---------------------------------------------------------------------------
# Discovery integration: .NET / EF Core projects
# ---------------------------------------------------------------------------


def test_discovery_detects_dotnet_efcore_project_and_embedded_queries(tmp_path, monkeypatch):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "orders-api"
    (root / "Data").mkdir(parents=True)
    (root / "orders-api.csproj").write_text(
        "<Project Sdk=\"Microsoft.NET.Sdk\">\n"
        "  <PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>\n"
        "  <ItemGroup>\n"
        "    <PackageReference Include=\"Microsoft.EntityFrameworkCore\" Version=\"8.0.0\" />\n"
        "    <PackageReference Include=\"Npgsql.EntityFrameworkCore.PostgreSQL\" Version=\"8.0.0\" />\n"
        "  </ItemGroup>\n"
        "</Project>\n",
        encoding="utf-8",
    )
    (root / "Data" / "OrderService.cs").write_text(
        "using Microsoft.EntityFrameworkCore;\n"
        "public class OrderService {\n"
        "    private readonly AppDbContext _db;\n"
        "    public Task<List<Order>> Paid() {\n"
        "        return _db.Orders.Where(o => o.Status == \"paid\").OrderBy(o => o.Id).Take(10).ToListAsync();\n"
        "    }\n"
        "    public List<Order> Raw() {\n"
        '        return _db.Orders.FromSqlRaw("SELECT id FROM orders WHERE status = \'paid\'").ToList();\n'
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    result = discover_project(root)
    assert "dotnet" in result.frameworks
    assert "efcore" in result.frameworks
    by_kind = {item.kind: item for item in result.embedded_queries}
    assert set(by_kind) == {"orm_builder", "raw_sql"}
    assert by_kind["orm_builder"].orm == "efcore"
    assert by_kind["orm_builder"].sql == (
        'SELECT * FROM "Orders" WHERE "Status" = \'paid\' ORDER BY "Id" ASC LIMIT 10'
    )
    assert by_kind["raw_sql"].orm == "efcore"

    yaml_text = generate_config_yaml(result)
    assert '"csharp"' in yaml_text
    assert "dotnet" not in yaml_text  # framework names are not written into config
    assert "No standalone query files found" in " ".join(result.recommendations)


def test_discovery_plain_csharp_project_is_dotnet_only(tmp_path, monkeypatch):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "console-app"
    root.mkdir()
    (root / "Console.csproj").write_text(
        "<Project Sdk=\"Microsoft.NET.Sdk\"><PropertyGroup>"
        "<TargetFramework>net8.0</TargetFramework></PropertyGroup></Project>\n",
        encoding="utf-8",
    )
    (root / "Program.cs").write_text("class Program { static void Main() {} }\n", encoding="utf-8")
    result = discover_project(root)
    assert "dotnet" in result.frameworks
    assert "efcore" not in result.frameworks
    assert result.embedded_queries == []


def test_discovery_detects_efcore_from_content_without_csproj(tmp_path, monkeypatch):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "ef-app"
    root.mkdir()
    (root / "App.cs").write_text(
        "using Microsoft.EntityFrameworkCore;\n"
        "public class App {\n"
        "    private readonly MyDbContext db;\n"
        "    public IQueryable<Order> Paid() => db.Orders.Where(o => o.Status == \"paid\");\n"
        "}\n",
        encoding="utf-8",
    )
    result = discover_project(root)
    assert "dotnet" in result.frameworks
    assert "efcore" in result.frameworks
    assert any(item.orm == "efcore" for item in result.embedded_queries)
