"""Stage 5 integration tests against a live PostgreSQL server.

Exercises real PEP 249 and SQLAlchemy instrumentation, request-scoped capture,
privacy redaction, N+1 analysis and before/after comparison on a throw-away
database. Optional Django instrumentation is covered by unit tests with fakes
and an optional live validation run (see docs/stage-5-implementation-report.md).
"""

from __future__ import annotations

import os
import uuid

import psycopg2
import pytest
from psycopg2 import sql as pg_sql

from traceimpact.benchmark.isolation import replace_database_in_dsn
from traceimpact.runtime.analyzer import analyze_capture
from traceimpact.runtime.compare import compare_captures
from traceimpact.runtime.integrations import (
    django_execute_wrapper,
    instrument_connection,
    instrument_sqlalchemy,
)
from traceimpact.runtime.recorder import RuntimeRecorder

pytestmark = pytest.mark.integration

MAINTENANCE_DSN = (
    os.environ.get("TRACEIMPACT_TEST_DATABASE_URL")
    or os.environ.get("PLANGUARD_TEST_DATABASE_URL")
    or "postgresql://postgres@localhost:5432/postgres"
)


def _connect(dsn: str):
    return psycopg2.connect(dsn, connect_timeout=3)


def _can_connect(dsn: str) -> bool:
    try:
        conn = _connect(dsn)
    except psycopg2.Error:
        return False
    conn.close()
    return True


@pytest.fixture(scope="session")
def pg_dsn() -> str:
    if not _can_connect(MAINTENANCE_DSN):
        pytest.skip(f"PostgreSQL is not reachable at {MAINTENANCE_DSN}")
    return MAINTENANCE_DSN


@pytest.fixture
def isolated_db(pg_dsn):
    name = f"traceimpact_s5_{uuid.uuid4().hex[:10]}"
    admin = _connect(pg_dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(name)))
    admin.close()
    dsn = replace_database_in_dsn(pg_dsn, name)
    try:
        yield dsn
    finally:
        admin = _connect(pg_dsn)
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(name)))
        admin.close()


def _seed_schema(dsn: str) -> None:
    conn = _connect(dsn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE customers (id integer PRIMARY KEY, email text NOT NULL)")
            cur.execute(
                "CREATE TABLE orders ("
                "id integer PRIMARY KEY, customer_id integer NOT NULL, status text NOT NULL)"
            )
            cur.execute("CREATE TABLE audit (note text)")
            cur.execute(
                "INSERT INTO customers (id, email) VALUES "
                "(1, 'alice@example.com'), (2, 'bob@example.com')"
            )
            cur.execute(
                "INSERT INTO orders (id, customer_id, status) "
                "SELECT g, 1, CASE WHEN g % 2 = 0 THEN 'paid' ELSE 'pending' END "
                "FROM generate_series(1, 6) g"
            )
    finally:
        conn.close()


def test_dbapi_instrumentation_captures_real_execute_executemany_and_errors(isolated_db):
    _seed_schema(isolated_db)
    recorder = RuntimeRecorder(
        project="stage5-integration",
        service="orders",
        environment="integration",
        auto_git=False,
    )
    raw = _connect(isolated_db)
    raw.autocommit = True
    connection = instrument_connection(recorder, raw, orm="raw", driver="psycopg2")
    try:
        with recorder.request(
            endpoint="/api/customers/{id}/orders",
            method="GET",
            endpoint_source="explicit",
            backend="orders",
        ) as handle:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT id FROM customers WHERE email = 'alice@example.com' AND id = %s",
                (1,),
            )
            customer_id = cursor.fetchone()[0]
            statuses: list[str] = []
            for order_id in range(1, 7):
                cursor.execute(
                    "SELECT status FROM orders WHERE customer_id = %s AND id = %s",
                    (customer_id, order_id),
                )
                statuses.append(cursor.fetchone()[0])
            cursor.executemany(
                "INSERT INTO audit (note) VALUES (%s)", [("row-a",), ("row-b",)]
            )
            handle.set_status(200)
        assert statuses == ["pending", "paid", "pending", "paid", "pending", "paid"]

        with pytest.raises(psycopg2.Error) as caught:
            with recorder.request(
                endpoint="/api/failing",
                method="GET",
                endpoint_source="explicit",
            ):
                cursor = connection.cursor()
                cursor.execute("SELECT * FROM missing_orders_table WHERE id = %s", (1,))
        assert caught.value is not None
    finally:
        connection.close()

    capture = recorder.finish()
    assert capture.metadata.requests_observed == 2
    assert capture.metadata.events_recorded == 9
    assert capture.metadata.internal_errors == 0
    payload = capture.model_dump_json()
    assert "alice@example.com" not in payload
    assert "does not exist" not in payload
    assert "missing_orders_table" in payload

    main_request, failing_request = capture.requests
    assert main_request.endpoint == "/api/customers/{id}/orders"
    assert main_request.status_code == 200
    assert len(main_request.queries) == 8
    outer, *inner, many = main_request.queries
    assert outer.sql == "SELECT id FROM customers WHERE email = %s AND id = %s"
    assert outer.orm == "raw" and outer.driver == "psycopg2"
    assert outer.bindings == 1
    assert len({event.shape_key for event in inner}) == 1
    assert len({event.binding_key for event in inner}) == 6
    assert many.executemany is True
    assert many.bindings == 0
    assert many.sql == "INSERT INTO audit (note) VALUES (%s)"

    assert failing_request.endpoint == "/api/failing"
    assert failing_request.error is True
    assert failing_request.status_code is None
    assert len(failing_request.queries) == 1
    error_event = failing_request.queries[0]
    assert error_event.status == "error"
    assert error_event.error_type == "UndefinedTable"
    assert error_event.sql == "SELECT * FROM missing_orders_table WHERE id = %s"

    analysis = analyze_capture(capture)
    endpoint = next(
        item for item in analysis.endpoints if item.operation == "GET /api/customers/{id}/orders"
    )
    assert endpoint.queries_per_request == 8.0
    assert endpoint.nplusone_occurrences == 1
    assert endpoint.redundant_executions == 5
    assert endpoint.redundant_db_time_ms > 0.0
    assert len(analysis.nplusone_findings) == 1
    finding = analysis.nplusone_findings[0]
    assert finding.classification == "n_plus_one"
    assert finding.confidence == "high"
    assert finding.total_executions == 6
    assert finding.max_executions_per_request == 6
    assert finding.max_distinct_bindings_per_request == 6
    assert finding.redundant_executions == 5
    assert finding.redundant_db_time_ms > 0.0
    assert "GET /api/customers/{id}/orders" in finding.endpoints
    assert analysis.query_endpoint_map
    assert {usage.operation for usage in analysis.query_endpoint_map} == {
        "GET /api/customers/{id}/orders",
        "GET /api/failing",
    }
    assert len(analysis.requests) == 2
    failing_summary = next(
        item for item in analysis.requests if item.operation == "GET /api/failing"
    )
    assert failing_summary.error is True
    assert "alice@example.com" not in analysis.model_dump_json()


def test_sqlalchemy_instrumentation_detects_real_n_plus_one_and_batched_improvement(isolated_db):
    pytest.importorskip("sqlalchemy")
    from sqlalchemy import create_engine, text

    _seed_schema(isolated_db)
    engine = create_engine(isolated_db, future=True)

    def run_n_plus_one(requests: int):
        recorder = RuntimeRecorder(
            project="stage5-integration",
            service="orders",
            environment="integration",
            auto_git=False,
        )
        unsubscribe = instrument_sqlalchemy(recorder, engine, orm="sqlalchemy")
        try:
            for _ in range(requests):
                with recorder.request(
                    endpoint="/api/customers/{id}/orders",
                    method="GET",
                    endpoint_source="explicit",
                    backend="n_plus_one",
                ) as handle:
                    with engine.connect() as conn:
                        customer_id = conn.execute(
                            text("SELECT id FROM customers WHERE id = :cid"), {"cid": 1}
                        ).scalar_one()
                        statuses = []
                        for order_id in range(1, 7):
                            statuses.append(
                                conn.execute(
                                    text(
                                        "SELECT status FROM orders "
                                        "WHERE customer_id = :cid AND id = :oid"
                                    ),
                                    {"cid": customer_id, "oid": order_id},
                                ).scalar_one()
                            )
                        handle.set_status(200)
                        assert len(statuses) == 6
        finally:
            unsubscribe()
        return recorder.finish()

    def run_batched(requests: int):
        recorder = RuntimeRecorder(
            project="stage5-integration",
            service="orders",
            environment="integration",
            auto_git=False,
        )
        unsubscribe = instrument_sqlalchemy(recorder, engine, orm="sqlalchemy")
        try:
            for _ in range(requests):
                with recorder.request(
                    endpoint="/api/customers/{id}/orders",
                    method="GET",
                    endpoint_source="explicit",
                    backend="batched",
                ) as handle:
                    with engine.connect() as conn:
                        customer_id = conn.execute(
                            text("SELECT id FROM customers WHERE id = :cid"), {"cid": 1}
                        ).scalar_one()
                        rows = conn.execute(
                            text(
                                "SELECT id, status FROM orders WHERE customer_id = :cid"
                            ),
                            {"cid": customer_id},
                        ).all()
                        handle.set_status(200)
                        assert len(rows) == 6
        finally:
            unsubscribe()
        return recorder.finish()

    # Warm up connections so pool setup is outside both captures.
    warmup_engine_recorder = RuntimeRecorder(project="warmup", auto_git=False)
    warmup_unsubscribe = instrument_sqlalchemy(warmup_engine_recorder, engine)
    try:
        with warmup_engine_recorder.request(endpoint="/api/warmup", method="GET"):
            with engine.connect() as conn:
                conn.execute(text("SELECT 1")).scalar_one()
    finally:
        warmup_unsubscribe()

    try:
        before = run_n_plus_one(3)
        after = run_batched(3)
    finally:
        engine.dispose()

    before_analysis = analyze_capture(before)
    after_analysis = analyze_capture(after)
    before_ep = next(iter(before_analysis.endpoints))
    after_ep = next(iter(after_analysis.endpoints))
    assert before_ep.queries_per_request == 7.0
    assert after_ep.queries_per_request == 2.0
    assert before_ep.nplusone_occurrences == 3
    assert after_ep.nplusone_occurrences == 0
    assert before_ep.redundant_executions == 15
    assert after_ep.redundant_executions == 0
    assert len(before_analysis.nplusone_findings) == 1
    finding = before_analysis.nplusone_findings[0]
    assert finding.classification == "n_plus_one"
    assert finding.confidence == "high"
    assert finding.total_executions == 18
    assert finding.max_executions_per_request == 6
    assert finding.redundant_executions == 15
    assert after_analysis.nplusone_findings == []
    before_payload = before.model_dump_json()
    assert "customer_id = %s AND id = %s" in before_payload
    assert ":cid" not in before_payload and ":oid" not in before_payload
    for request in before.requests:
        for event in request.queries:
            assert event.orm == "sqlalchemy"
            assert event.driver == "postgresql"
            assert event.duration_ms > 0.0

    report = compare_captures(
        before,
        after,
        min_requests=3,
        latency_threshold_pct=1000.0,
        before_label="before-real",
        after_label="after-real",
    )
    assert report.verdict == "improved"
    assert len(report.endpoints) == 1
    item = report.endpoints[0]
    assert item.operation == "GET /api/customers/{id}/orders"
    assert item.before_queries_per_request == 7.0
    assert item.after_queries_per_request == 2.0
    assert item.queries_per_request_delta_pct == pytest.approx(-71.43, abs=0.01)
    assert item.nplusone_before == 3
    assert item.nplusone_after == 0
    assert item.redundant_db_time_before_ms > 0.0
    assert item.redundant_db_time_after_ms == 0.0
    assert item.warnings == []
    assert item.verdict == "improved"
    assert any("queries/request 7.00 -> 2.00" in line for line in item.evidence)
    assert any("N+1 occurrences 3 -> 0" in line for line in item.evidence)


def _django_settings_database(dsn: str) -> dict:
    from urllib.parse import unquote, urlparse

    parsed = urlparse(dsn)
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": parsed.path.lstrip("/"),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "localhost",
        "PORT": str(parsed.port or 5432),
    }


def test_django_execute_wrapper_records_live_queries_with_actual_django(isolated_db):
    pytest.importorskip("django")
    _seed_schema(isolated_db)
    from django.conf import settings

    database = _django_settings_database(isolated_db)
    if not settings.configured:
        settings.configure(
            DEBUG=False,
            DATABASES={"default": database},
            INSTALLED_APPS=[],
            USE_TZ=False,
        )
    else:
        settings.DATABASES["default"].update(database)
    from django.db import connection

    connection.close()
    recorder = RuntimeRecorder(
        project="stage5-integration",
        service="django",
        environment="integration",
        auto_git=False,
    )
    try:
        with recorder.request(
            endpoint="/api/customers/{id}/orders",
            method="GET",
            endpoint_source="explicit",
            backend="django-raw-cursor",
        ) as handle:
            with connection.execute_wrapper(django_execute_wrapper(recorder)):
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id FROM customers WHERE email = 'alice@example.com' "
                        "AND id = %s",
                        [1],
                    )
                    customer_id = cursor.fetchone()[0]
                    for order_id in range(1, 7):
                        cursor.execute(
                            "SELECT status FROM orders WHERE customer_id = %s "
                            "AND id = %s",
                            [customer_id, order_id],
                        )
                        assert cursor.fetchone()[0] in {"pending", "paid"}
            handle.set_status(200)
    finally:
        connection.close()

    capture = recorder.finish()
    assert capture.metadata.requests_observed == 1
    assert capture.metadata.events_recorded == 7
    payload = capture.model_dump_json()
    assert "alice@example.com" not in payload
    queries = capture.requests[0].queries
    assert len(queries) == 7
    assert all(event.orm == "django" and event.driver == "django" for event in queries)
    assert all(event.status == "ok" for event in queries)
    assert queries[0].sql == "SELECT id FROM customers WHERE email = %s AND id = %s"
    assert len({event.binding_key for event in queries[1:]}) == 6
    analysis = analyze_capture(capture)
    endpoint = next(iter(analysis.endpoints))
    assert endpoint.queries_per_request == 7.0
    assert endpoint.nplusone_occurrences == 1
    assert endpoint.redundant_executions == 5
    assert len(analysis.nplusone_findings) == 1
    assert analysis.nplusone_findings[0].classification == "n_plus_one"
    assert analysis.nplusone_findings[0].confidence == "high"
