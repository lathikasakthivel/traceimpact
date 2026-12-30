"""Unit tests for opt-in runtime instrumentation integrations."""

from __future__ import annotations

import asyncio
import sys
import types
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from traceimpact.runtime.integrations import (
    ASGIRuntimeMiddleware,
    InstrumentedConnection,
    InstrumentedCursor,
    RuntimeMiddleware,
    django_execute_wrapper,
    django_instrumentation,
    instrument_connection,
    instrument_sqlalchemy,
)
from traceimpact.runtime.recorder import RuntimeRecorder

_MISSING = object()


class FakeDbError(Exception):
    pass


class FakeCursor:
    def __init__(self, *, result: object = "result", error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple] = []
        self.closed = False
        self.entered = False
        self.exited_with: tuple | None = None
        self.rows = [("row-1",), ("row-2",)]
        self.description = "fake-description"

    def execute(self, sql, params=_MISSING):
        self.calls.append(("execute", sql, params))
        if self.error is not None:
            raise self.error
        return self.result

    def executemany(self, sql, seq_of_params):
        self.calls.append(("executemany", sql, seq_of_params))
        if self.error is not None:
            raise self.error
        return self.result

    def fetchall(self):
        return list(self.rows)

    def close(self):
        self.closed = True

    def __iter__(self):
        return iter(self.rows)

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited_with = (exc_type, exc, tb)
        self.closed = True
        return False


class FakeConnection:
    def __init__(self, cursor: FakeCursor | None = None) -> None:
        self.raw_cursor = cursor or FakeCursor()
        self.cursor_calls: list[tuple[tuple, dict]] = []
        self.commits = 0
        self.closed = False
        self.entered = False
        self.exited_with: tuple | None = None
        self.autocommit = False

    def cursor(self, *args, **kwargs):
        self.cursor_calls.append((args, kwargs))
        return self.raw_cursor

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited_with = (exc_type, exc, tb)
        return False


# ---------------------------------------------------------------------------
# PEP 249 DB-API proxies
# ---------------------------------------------------------------------------


def test_cursor_execute_and_executemany_record_sanitized_events_and_return_results():
    recorder = RuntimeRecorder(auto_git=False)
    raw = FakeCursor(result={"rows": 1})
    cursor = InstrumentedCursor(raw, recorder, orm="raw", driver="psycopg2")
    secret = "alice@example.com"
    with recorder.request(endpoint="/api/customers", method="GET"):
        first = cursor.execute(
            f"SELECT * FROM customers WHERE email = '{secret}' AND id = %s", (7,)
        )
        second = cursor.execute("SELECT * FROM customers WHERE id = %s")
        third = cursor.executemany(
            "UPDATE orders SET status = %s WHERE id = %s",
            [("paid", 1), ("shipped", 2)],
        )

    assert first == second == third == {"rows": 1}
    # The application's raw SQL/parameters are passed through untouched.
    assert raw.calls[0][1].startswith("SELECT * FROM customers WHERE email = 'alice@")
    assert raw.calls[0][2] == (7,)
    assert raw.calls[1] == ("execute", "SELECT * FROM customers WHERE id = %s", _MISSING)

    capture = recorder.finish()
    assert capture.metadata.events_recorded == 3
    queries = capture.requests[0].queries
    assert len(queries) == 3
    assert secret not in capture.model_dump_json()
    first_event, second_event, third_event = queries
    assert first_event.sql == "SELECT * FROM customers WHERE email = %s AND id = %s"
    assert first_event.bindings == 1
    assert first_event.executemany is False
    assert first_event.orm == "raw" and first_event.driver == "psycopg2"
    assert first_event.duration_ms >= 0.0
    assert second_event.bindings == 0
    assert third_event.sql == "UPDATE orders SET status = %s WHERE id = %s"
    assert third_event.executemany is True
    assert third_event.bindings == 0
    assert third_event.statement_type == "update"


def test_cursor_error_is_recorded_without_message_and_reraised_unchanged():
    recorder = RuntimeRecorder(auto_git=False)
    error = FakeDbError("password=top-secret-value")
    raw = FakeCursor(error=error)
    cursor = InstrumentedCursor(raw, recorder, driver="psycopg2")
    with recorder.request(endpoint="/api/fail"):
        with pytest.raises(FakeDbError) as caught:
            cursor.execute("SELECT * FROM accounts WHERE token = 'literal-secret' AND id = %s", (1,))
    assert caught.value is error

    capture = recorder.finish()
    event = capture.requests[0].queries[0]
    assert event.status == "error"
    assert event.error_type == "FakeDbError"
    assert "password" not in capture.model_dump_json()
    assert "top-secret-value" not in capture.model_dump_json()
    assert "literal-secret" not in capture.model_dump_json()


def test_cursor_pass_through_delegation_context_manager_and_iteration():
    raw = FakeCursor()
    recorder = RuntimeRecorder(auto_git=False)
    cursor = InstrumentedCursor(raw, recorder)
    assert cursor.fetchall() == raw.rows
    assert cursor.description == "fake-description"
    assert list(cursor) == raw.rows
    with cursor as entered:
        assert entered is cursor
        assert raw.entered is True
    assert raw.closed is True
    assert raw.exited_with == (None, None, None)

    with pytest.raises(KeyError):
        with cursor:
            raise KeyError("app failure")
    assert raw.exited_with[0] is KeyError


def test_cursor_recorder_failure_is_isolated_for_success_and_database_errors(monkeypatch):
    recorder = RuntimeRecorder(auto_git=False)

    def broken(*_args, **_kwargs):
        raise RuntimeError("recorder internal failure")

    monkeypatch.setattr(recorder, "record_query", broken)
    raw = FakeCursor(result="ok")
    cursor = InstrumentedCursor(raw, recorder)
    with recorder.request(endpoint="/api/isolated"):
        assert cursor.execute("SELECT 1") == "ok"

        db_error = FakeDbError("database secret message")
        raw.error = db_error
        with pytest.raises(FakeDbError) as caught:
            cursor.execute("SELECT 2")
        assert caught.value is db_error

    capture = recorder.finish()
    assert capture.requests[0].queries == []
    assert capture.metadata.internal_errors == 2


def test_connection_proxy_delegates_state_and_wraps_cursors():
    recorder = RuntimeRecorder(auto_git=False)
    raw_connection = FakeConnection()
    connection = instrument_connection(recorder, raw_connection, orm="raw")

    assert isinstance(connection, InstrumentedConnection)
    assert connection.commits == 0
    connection.commit()
    assert raw_connection.commits == 1
    connection.autocommit = True
    assert raw_connection.autocommit is True
    assert "autocommit" not in connection.__dict__

    cursor = connection.cursor("named", scrollable=True)
    assert isinstance(cursor, InstrumentedCursor)
    assert raw_connection.cursor_calls == [(("named",), {"scrollable": True})]

    with connection as entered:
        assert entered is connection
        assert raw_connection.entered is True
        with recorder.request(endpoint="/api/orders"):
            cursor.execute("SELECT * FROM orders WHERE id = %s", (5,))
    assert raw_connection.exited_with == (None, None, None)
    capture = recorder.finish()
    event = capture.requests[0].queries[0]
    assert event.orm == "raw"
    assert event.bindings == 1


def test_connection_driver_is_inferred_from_dbapi_module_when_not_given():
    class PsycopgCursor(FakeCursor):
        pass

    PsycopgCursor.__module__ = "psycopg2.extensions"

    class PsycopgConnection(FakeConnection):
        pass

    PsycopgConnection.__module__ = "psycopg2.extensions"

    recorder = RuntimeRecorder(auto_git=False)
    raw = PsycopgConnection(cursor=PsycopgCursor())
    connection = instrument_connection(recorder, raw)
    with recorder.request(endpoint="/api/inferred"):
        connection.cursor().execute("SELECT 1")
    capture = recorder.finish()
    assert capture.requests[0].queries[0].driver == "psycopg2"


# ---------------------------------------------------------------------------
# SQLAlchemy listener integration (fake sqlalchemy.event module)
# ---------------------------------------------------------------------------


class FakeEventRegistry:
    def __init__(self) -> None:
        self.listeners: dict[str, list] = {}

    def listen(self, target, name, fn):
        assert target is not None
        self.listeners.setdefault(name, []).append(fn)

    def remove(self, target, name, fn):
        self.listeners[name].remove(fn)

    def fire(self, name, *args):
        return [fn(*args) for fn in self.listeners.get(name, [])]


@pytest.fixture
def fake_sqlalchemy_event(monkeypatch):
    registry = FakeEventRegistry()
    module = types.ModuleType("sqlalchemy")
    module.event = registry
    monkeypatch.setitem(sys.modules, "sqlalchemy", module)
    return registry


def test_sqlalchemy_listeners_record_nested_queries_and_unsubscribe(fake_sqlalchemy_event):
    recorder = RuntimeRecorder(auto_git=False)
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    unsubscribe = instrument_sqlalchemy(recorder, engine, orm="sqlalchemy")
    assert set(fake_sqlalchemy_event.listeners) == {
        "before_cursor_execute",
        "after_cursor_execute",
        "handle_error",
    }
    new_connection = SimpleNamespace(info={})
    cursor = object()

    with recorder.request(endpoint="/api/orders"):
        fake_sqlalchemy_event.fire(
            "before_cursor_execute",
            new_connection,
            cursor,
            "SELECT * FROM orders WHERE customer_id = %(cid)s",
            {"cid": 9},
            None,
            False,
        )
        fake_sqlalchemy_event.fire(
            "before_cursor_execute",
            new_connection,
            cursor,
            "SELECT * FROM order_items WHERE order_id = %(oid)s",
            {"oid": 10},
            None,
            True,
        )
        assert len(new_connection.info["traceimpact_exec_stack"]) == 2
        fake_sqlalchemy_event.fire(
            "after_cursor_execute",
            new_connection,
            cursor,
            "ignored inner after",
            None,
            None,
            False,
        )
        fake_sqlalchemy_event.fire(
            "after_cursor_execute",
            new_connection,
            cursor,
            "ignored outer after",
            None,
            None,
            False,
        )
    assert new_connection.info["traceimpact_exec_stack"] == []
    capture = recorder.finish()
    queries = capture.requests[0].queries
    # Inner execution completes first, so its event is observed first (LIFO).
    assert len(queries) == 2
    assert "order_id = %s" in queries[0].sql
    assert "customer_id = %s" in queries[1].sql
    assert queries[0].bindings == 1 and queries[1].bindings == 1
    assert queries[0].executemany is True and queries[1].executemany is False
    assert queries[0].orm == "sqlalchemy"
    assert queries[0].driver == "postgresql"
    assert queries[0].duration_ms >= 0.0

    unsubscribe()
    assert fake_sqlalchemy_event.listeners == {
        "before_cursor_execute": [],
        "after_cursor_execute": [],
        "handle_error": [],
    }
    # Unsubscribing again is harmless.
    unsubscribe()


def test_sqlalchemy_after_without_before_and_handle_error_paths(fake_sqlalchemy_event):
    recorder = RuntimeRecorder(auto_git=False)
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    unsubscribe = instrument_sqlalchemy(recorder, engine)
    connection = SimpleNamespace(info={})

    with recorder.request(endpoint="/api/edge"):
        fake_sqlalchemy_event.fire(
            "after_cursor_execute",
            connection,
            object(),
            "SELECT 1",
            (),
            None,
            False,
        )
        error = FakeDbError("secret db error")
        fake_sqlalchemy_event.fire(
            "before_cursor_execute",
            connection,
            object(),
            "UPDATE orders SET status = %s WHERE id = %s",
            ("paid", 5),
            None,
            False,
        )
        fake_sqlalchemy_event.fire(
            "handle_error",
            SimpleNamespace(
                connection=connection,
                original_exception=error,
                statement="fallback statement",
                parameters=(1,),
                executemany=False,
            ),
        )
        # No stack and no statement means nothing to record.
        fake_sqlalchemy_event.fire(
            "handle_error",
            SimpleNamespace(connection=connection, statement=None),
        )
        # Non-statement parameters still record a generic error class.
        fake_sqlalchemy_event.fire(
            "handle_error",
            SimpleNamespace(
                connection=SimpleNamespace(info={}),
                statement="SELECT broken",
                parameters=None,
                executemany=True,
            ),
        )
    unsubscribe()

    capture = recorder.finish()
    queries = capture.requests[0].queries
    assert len(queries) == 3
    assert queries[0].sql == "SELECT %s"  # literal 1 normalized
    assert queries[1].status == "error"
    assert queries[1].error_type == "FakeDbError"
    assert queries[1].sql == "UPDATE orders SET status = %s WHERE id = %s"
    assert queries[2].status == "error"
    assert queries[2].error_type == "RuntimeError"
    assert queries[2].executemany is True
    assert "secret db error" not in capture.model_dump_json()


def test_sqlalchemy_listener_failures_are_isolated(monkeypatch, fake_sqlalchemy_event):
    recorder = RuntimeRecorder(auto_git=False)
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    unsubscribe = instrument_sqlalchemy(recorder, engine)

    class InfoFailure:
        @property
        def info(self):
            raise RuntimeError("connection info failed")

    # Must never raise into the application/driver event loop.
    fake_sqlalchemy_event.fire("before_cursor_execute", InfoFailure(), object(), "SELECT 1", None, None, False)
    fake_sqlalchemy_event.fire("after_cursor_execute", InfoFailure(), object(), "SELECT 1", None, None, False)

    def broken_record(*_args, **_kwargs):
        raise RuntimeError("recorder failed")

    monkeypatch.setattr(recorder, "record_query", broken_record)
    connection = SimpleNamespace(info={})
    fake_sqlalchemy_event.fire("after_cursor_execute", connection, object(), "SELECT 2", None, None, False)
    unsubscribe()
    capture = recorder.finish()
    assert capture.metadata.internal_errors >= 3


# ---------------------------------------------------------------------------
# Django execute wrapper
# ---------------------------------------------------------------------------


def test_django_execute_wrapper_passes_through_and_records_success_and_errors():
    recorder = RuntimeRecorder(auto_git=False)
    wrapper = django_execute_wrapper(recorder)
    calls: list[tuple] = []
    marker = object()

    def execute(sql, params, many, context):
        calls.append((sql, params, many, context))
        if sql.startswith("BROKEN"):
            raise FakeDbError("django secret error")
        return marker

    context = {"alias": "default"}
    with recorder.request(endpoint="/api/django"):
        result = wrapper(execute, "SELECT * FROM orders WHERE id = %s", (5,), False, context)
        many_result = wrapper(
            execute,
            "INSERT INTO audit (id, note) VALUES (%s, %s)",
            [(1, "private-note"), (2, "other-private")],
            True,
            context,
        )
        with pytest.raises(FakeDbError) as caught:
            wrapper(execute, "BROKEN SELECT 'literal-secret' WHERE token = %s", ("param-secret",), False, context)

    assert result is marker and many_result is marker
    assert calls == [
        ("SELECT * FROM orders WHERE id = %s", (5,), False, context),
        ("INSERT INTO audit (id, note) VALUES (%s, %s)", [(1, "private-note"), (2, "other-private")], True, context),
        ("BROKEN SELECT 'literal-secret' WHERE token = %s", ("param-secret",), False, context),
    ]
    assert str(caught.value) == "django secret error"
    capture = recorder.finish()
    queries = capture.requests[0].queries
    assert len(queries) == 3
    assert queries[0].orm == "django" and queries[0].driver == "django"
    assert queries[0].sql == "SELECT * FROM orders WHERE id = %s"
    assert queries[0].bindings == 1
    assert queries[1].executemany is True and queries[1].bindings == 0
    assert queries[2].status == "error"
    assert queries[2].error_type == "FakeDbError"
    payload = capture.model_dump_json()
    for secret in ("literal-secret", "param-secret", "private-note", "other-private", "django secret error"):
        assert secret not in payload


def test_django_execute_wrapper_isolates_recorder_failures(monkeypatch):
    recorder = RuntimeRecorder(auto_git=False)

    def broken(*_args, **_kwargs):
        raise RuntimeError("recorder failed")

    monkeypatch.setattr(recorder, "record_query", broken)
    wrapper = django_execute_wrapper(recorder)

    def execute(sql, params, many, context):
        if sql == "FAIL":
            raise FakeDbError("app error")
        return "ok"

    with recorder.request(endpoint="/api/django"):
        assert wrapper(execute, "SELECT 1", None, False, {}) == "ok"
        with pytest.raises(FakeDbError):
            wrapper(execute, "FAIL", None, False, {})
    capture = recorder.finish()
    assert capture.requests[0].queries == []
    assert capture.metadata.internal_errors == 2


def test_django_instrumentation_context_manager_installs_and_removes_wrapper():
    recorder = RuntimeRecorder(auto_git=False)

    class FakeDjangoConnection:
        def __init__(self):
            self.installed = None
            self.exited = 0

        @contextmanager
        def execute_wrapper(self, wrapper):
            self.installed = wrapper
            try:
                yield self
            finally:
                self.installed = None
                self.exited += 1

    connection = FakeDjangoConnection()
    calls: list[tuple] = []

    def execute(sql, params, many, context):
        calls.append((sql, params, many, context))
        return "executed"

    with django_instrumentation(recorder, connection) as yielded:
        assert yielded is recorder
        assert callable(connection.installed)
        with recorder.request(endpoint="/api/django-context"):
            assert connection.installed(execute, "SELECT 1", None, False, {}) == "executed"
    assert connection.installed is None
    assert connection.exited == 1
    assert calls == [("SELECT 1", None, False, {})]
    capture = recorder.finish()
    assert capture.requests[0].queries[0].sql == "SELECT %s"
    assert capture.requests[0].queries[0].orm == "django"


# ---------------------------------------------------------------------------
# WSGI and ASGI middleware
# ---------------------------------------------------------------------------


class _ResponseIterable:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self):
        return iter(self._chunks)

    def close(self):
        self.closed = True


def test_wsgi_middleware_attributes_framework_route_status_and_body():
    recorder = RuntimeRecorder(auto_git=False)
    resolver_calls: list[object] = []
    start_calls: list[tuple] = []
    write_calls: list[bytes] = []
    environ = {"REQUEST_METHOD": "post", "PATH_INFO": "/api/orders/123"}

    def resolver(value):
        resolver_calls.append(value)
        return "/api/orders/{id}", "post"

    body = _ResponseIterable([b"hello ", b"world"])

    def app(wsgi_environ, start_response):
        assert wsgi_environ is environ
        recorder.record_query("SELECT * FROM orders WHERE id = %s", (123,))
        write = start_response("201 Created", [("Content-Type", "text/plain")])
        write(b"ignored-write-return")
        return body

    middleware = RuntimeMiddleware(app, recorder, endpoint_resolver=resolver)
    response = middleware(environ, lambda *args: (start_calls.append(args), lambda data: write_calls.append(data))[1])
    assert list(response) == [b"hello ", b"world"]
    assert body.closed is True
    assert resolver_calls == [environ]
    assert start_calls == [("201 Created", [("Content-Type", "text/plain")], None)]
    assert write_calls == [b"ignored-write-return"]

    capture = recorder.finish()
    assert len(capture.requests) == 1
    request = capture.requests[0]
    assert request.endpoint == "/api/orders/{id}"
    assert request.method == "POST"
    assert request.endpoint_source == "framework_route"
    assert request.mapping_source == "observed"
    assert request.status_code == 201
    assert request.duration_ms is not None and request.duration_ms >= 0.0
    assert len(request.queries) == 1


def test_wsgi_middleware_falls_back_to_templated_path_and_ignores_query_string():
    recorder = RuntimeRecorder(auto_git=False)
    environ = {
        "REQUEST_METHOD": "get",
        "PATH_INFO": "/api/orders/987654",
        "QUERY_STRING": "token=query-secret",
    }

    def app(wsgi_environ, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    middleware = RuntimeMiddleware(app, recorder)
    assert list(middleware(environ, lambda *args: None)) == [b"ok"]
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.endpoint == "/api/orders/{id}"
    assert request.method == "GET"
    assert request.endpoint_source == "path_template"
    assert request.mapping_source == "observed"
    assert request.status_code == 200
    assert "query-secret" not in capture.model_dump_json()
    assert "987654" not in capture.model_dump_json()


def test_wsgi_middleware_isolates_resolver_and_status_failures():
    recorder = RuntimeRecorder(auto_git=False)

    def resolver(_environ):
        raise RuntimeError("resolver secret detail")

    def app(wsgi_environ, start_response):
        start_response("not-a-status", [])
        return [b"ok"]

    middleware = RuntimeMiddleware(app, recorder, endpoint_resolver=resolver)
    assert list(middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/items/5"}, lambda *args: None)) == [b"ok"]
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.endpoint == "/api/items/{id}"
    assert request.endpoint_source == "path_template"
    assert request.status_code is None
    assert capture.metadata.internal_errors == 1
    assert "resolver secret detail" not in capture.model_dump_json()


def test_wsgi_middleware_records_error_and_propagates_application_exception():
    recorder = RuntimeRecorder(auto_git=False)

    def app(environ, start_response):
        recorder.record_query("SELECT 1")
        raise FakeDbError("app exploded with secret")

    middleware = RuntimeMiddleware(app, recorder)
    with pytest.raises(FakeDbError, match="app exploded with secret"):
        list(middleware({"REQUEST_METHOD": "GET", "PATH_INFO": "/fail"}, lambda *args: None))
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.error is True
    assert request.endpoint == "/fail"
    assert request.duration_ms is not None
    assert "exploded" not in capture.model_dump_json()


def test_asgi_middleware_explicit_resolver_status_and_body_pass_through():
    recorder = RuntimeRecorder(auto_git=False)
    sent: list[dict] = []

    async def app(scope, receive, send):
        recorder.record_query("SELECT * FROM orders WHERE id = %s", (12,))
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    middleware = ASGIRuntimeMiddleware(
        app, recorder, endpoint_resolver=lambda scope: ("/api/orders/{id}", "post")
    )
    scope = {"type": "http", "method": "post", "path": "/api/orders/12"}
    asyncio.run(middleware(scope, receive, send))
    assert sent == [
        {"type": "http.response.start", "status": 202, "headers": []},
        {"type": "http.response.body", "body": b"ok", "more_body": False},
    ]
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.endpoint == "/api/orders/{id}"
    assert request.method == "POST"
    assert request.endpoint_source == "framework_route"
    assert request.status_code == 202
    assert request.duration_ms is not None and request.duration_ms >= 0.0
    assert len(request.queries) == 1


def test_asgi_middleware_uses_route_object_then_path_template_and_skips_non_http():
    async def record_only_app(scope, receive, send):
        if scope.get("record"):
            recorder.record_query("SELECT 1")
        await send({"type": "app.called"})

    # Route object with path_format wins over the concrete path.
    recorder = RuntimeRecorder(auto_git=False)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    middleware = ASGIRuntimeMiddleware(record_only_app, recorder)
    scope = {
        "type": "http",
        "method": "get",
        "path": "/api/items/44",
        "route": SimpleNamespace(path_format="/api/items/{id}", path="/wrong"),
    }
    asyncio.run(middleware(scope, async_noop_receive, send))
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.endpoint == "/api/items/{id}"
    assert request.endpoint_source == "framework_route"
    assert request.method == "GET"

    # Route object fallback path and then plain path template.
    route_path_recorder = RuntimeRecorder(auto_git=False)
    middleware = ASGIRuntimeMiddleware(record_only_app, route_path_recorder)
    asyncio.run(
        middleware(
            {"type": "http", "method": "GET", "path": "/api/items/45", "route": SimpleNamespace(path="/api/routes/{name}")},
            async_noop_receive,
            send,
        )
    )
    route_request = route_path_recorder.finish().requests[0]
    assert route_request.endpoint == "/api/routes/{name}"
    assert route_request.endpoint_source == "framework_route"

    path_recorder = RuntimeRecorder(auto_git=False)
    middleware = ASGIRuntimeMiddleware(record_only_app, path_recorder)
    asyncio.run(
        middleware(
            {"type": "http", "method": "GET", "path": "/api/items/1234"},
            async_noop_receive,
            send,
        )
    )
    path_request = path_recorder.finish().requests[0]
    assert path_request.endpoint == "/api/items/{id}"
    assert path_request.endpoint_source == "path_template"

    # Non-HTTP scopes pass through without starting a request scope.
    lifespan_recorder = RuntimeRecorder(auto_git=False)
    middleware = ASGIRuntimeMiddleware(record_only_app, lifespan_recorder)
    asyncio.run(middleware({"type": "lifespan"}, async_noop_receive, send))
    lifespan_capture = lifespan_recorder.finish()
    assert lifespan_capture.requests == []
    assert lifespan_capture.metadata.requests_observed == 0
    assert sent[-1] == {"type": "app.called"}


def test_asgi_middleware_isolates_resolver_failure_and_records_exception():
    async def send(message):
        pass

    async def resolver_failure_app(scope, receive, send):
        recorder.record_query("SELECT 1")
        await send({"type": "http.response.start", "status": 200})

    recorder = RuntimeRecorder(auto_git=False)
    middleware = ASGIRuntimeMiddleware(
        resolver_failure_app,
        recorder,
        endpoint_resolver=lambda scope: 1 / 0,
    )
    asyncio.run(
        middleware(
            {"type": "http", "method": "GET", "path": "/api/things/8"},
            async_noop_receive,
            send,
        )
    )
    capture = recorder.finish()
    request = capture.requests[0]
    assert request.endpoint == "/api/things/{id}"
    assert request.endpoint_source == "path_template"
    assert request.status_code == 200
    assert capture.metadata.internal_errors == 1

    async def exploding_app(scope, receive, send):
        recorder.record_query("SELECT 2")
        raise FakeDbError("asgi app failure")

    error_recorder = RuntimeRecorder(auto_git=False)
    exploding = ASGIRuntimeMiddleware(exploding_app, error_recorder)
    with pytest.raises(FakeDbError, match="asgi app failure"):
        asyncio.run(
            exploding(
                {"type": "http", "method": "GET", "path": "/explode"},
                async_noop_receive,
                send,
            )
        )
    error_capture = error_recorder.finish()
    error_request = error_capture.requests[0]
    assert error_request.error is True
    assert error_request.endpoint == "/explode"
    assert error_request.duration_ms is not None
    assert "asgi app failure" not in error_capture.model_dump_json()


async def async_noop_receive():
    return {"type": "http.request", "body": b"", "more_body": False}
