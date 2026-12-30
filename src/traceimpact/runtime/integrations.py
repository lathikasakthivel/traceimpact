"""Opt-in runtime instrumentation integrations (no new required dependencies).

Every integration is opt-in from application code, wraps or listens to an
existing database/request boundary, and is failure-isolated: recorder faults
are swallowed and counted in the capture metadata. Application queries,
results and exceptions are passed through unchanged.

Provided integrations:

* :func:`instrument_connection` - proxy for any PEP 249 DB-API connection
  (psycopg2, pg8000, ...).
* :func:`instrument_sqlalchemy` - SQLAlchemy engine/connection event listeners;
  returns an idempotent unsubscribe callable.
* :func:`django_execute_wrapper` / :func:`django_instrumentation` - Django
  ``connection.execute_wrapper`` helper.
* :class:`RuntimeMiddleware` - WSGI middleware with optional endpoint resolver.
* :class:`ASGIRuntimeMiddleware` - ASGI middleware with optional resolver and
  route-object support.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from traceimpact.runtime.recorder import RuntimeRecorder, template_path

_MISSING = object()


def _driver_from(obj: Any) -> Optional[str]:
    module = getattr(type(obj), "__module__", None)
    if not module:
        return None
    return str(module).split(".", 1)[0] or None


class InstrumentedCursor:
    """DB-API cursor proxy recording ``execute`` / ``executemany`` timings."""

    def __init__(
        self,
        cursor: Any,
        recorder: RuntimeRecorder,
        *,
        orm: Optional[str] = None,
        driver: Optional[str] = None,
    ) -> None:
        self._cursor = cursor
        self._recorder = recorder
        self._orm = orm
        self._driver = driver or _driver_from(cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __iter__(self):
        return iter(self._cursor)

    def __enter__(self) -> "InstrumentedCursor":
        enter = getattr(self._cursor, "__enter__", None)
        if enter is not None:
            enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        exit_ = getattr(self._cursor, "__exit__", None)
        if exit_ is not None:
            return exit_(exc_type, exc, tb)
        close = getattr(self._cursor, "close", None)
        if close is not None:
            close()
        return False

    def _run(
        self,
        method_name: str,
        sql: Any,
        params: Any,
        *,
        executemany: bool,
        supplied: bool,
    ) -> Any:
        method = getattr(self._cursor, method_name)
        start = time.perf_counter()
        try:
            if supplied:
                result = method(sql, params)
            else:
                result = method(sql)
        except BaseException as exc:
            duration = (time.perf_counter() - start) * 1000.0
            try:
                self._recorder.record_query(
                    sql,
                    None if (executemany or not supplied) else params,
                    duration_ms=duration,
                    executemany=executemany,
                    error=exc,
                    orm=self._orm,
                    driver=self._driver,
                )
            except Exception:
                self._recorder.note_internal_error()
            raise
        duration = (time.perf_counter() - start) * 1000.0
        try:
            self._recorder.record_query(
                sql,
                None if (executemany or not supplied) else params,
                duration_ms=duration,
                executemany=executemany,
                orm=self._orm,
                driver=self._driver,
            )
        except Exception:
            self._recorder.note_internal_error()
        return result

    def execute(self, sql: Any, params: Any = _MISSING) -> Any:
        return self._run("execute", sql, params, executemany=False, supplied=params is not _MISSING)

    def executemany(self, sql: Any, seq_of_params: Any) -> Any:
        return self._run(
            "executemany", sql, seq_of_params, executemany=True, supplied=True
        )


class InstrumentedConnection:
    """DB-API connection proxy returning :class:`InstrumentedCursor`."""

    def __init__(
        self,
        connection: Any,
        recorder: RuntimeRecorder,
        *,
        orm: Optional[str] = None,
        driver: Optional[str] = None,
    ) -> None:
        object.__setattr__(self, "_connection", connection)
        object.__setattr__(self, "_recorder", recorder)
        object.__setattr__(self, "_orm", orm)
        object.__setattr__(self, "_driver", driver or _driver_from(connection))

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_connection"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_connection"), name, value)

    def __enter__(self) -> "InstrumentedConnection":
        enter = getattr(self._connection, "__enter__", None)
        if enter is not None:
            enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        exit_ = getattr(self._connection, "__exit__", None)
        if exit_ is not None:
            return exit_(exc_type, exc, tb)
        return False

    def cursor(self, *args: Any, **kwargs: Any) -> InstrumentedCursor:
        return InstrumentedCursor(
            self._connection.cursor(*args, **kwargs),
            self._recorder,
            orm=self._orm,
            driver=self._driver,
        )


def instrument_connection(
    recorder: RuntimeRecorder,
    connection: Any,
    *,
    orm: Optional[str] = None,
    driver: Optional[str] = None,
) -> InstrumentedConnection:
    """Wrap a PEP 249 connection so executions are recorded for ``recorder``."""
    return InstrumentedConnection(connection, recorder, orm=orm, driver=driver)


def instrument_sqlalchemy(
    recorder: RuntimeRecorder,
    engine: Any,
    *,
    orm: str = "sqlalchemy",
    driver: Optional[str] = None,
) -> Callable[[], None]:
    """Attach SQLAlchemy cursor execution events to ``engine``/``connection``.

    Requires SQLAlchemy to already be installed in the application (imported
    lazily here). Returns a callable that removes the listeners.
    """
    from sqlalchemy import event

    resolved_driver = driver or getattr(getattr(engine, "dialect", None), "name", None)
    stack_key = "traceimpact_exec_stack"

    def _push(conn: Any, statement: Any, parameters: Any, executemany: bool) -> None:
        info = conn.info
        stack = info.get(stack_key)
        if stack is None:
            stack = []
            info[stack_key] = stack
        stack.append((time.perf_counter(), statement, parameters, bool(executemany)))

    def _pop(conn: Any) -> tuple[float, Any, Any, bool]:
        now = time.perf_counter()
        info = getattr(conn, "info", None)
        stack = info.get(stack_key) if info is not None and hasattr(info, "get") else None
        if stack:
            started, statement, parameters, executemany = stack.pop()
            return started, statement, parameters, executemany
        return now, None, None, False

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        try:
            _push(conn, statement, parameters, executemany)
        except Exception:
            recorder.note_internal_error()

    def after_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        try:
            started, stacked_statement, stacked_params, stacked_many = _pop(conn)
            duration = (time.perf_counter() - started) * 1000.0
            recorder.record_query(
                stacked_statement if stacked_statement is not None else statement,
                stacked_params if stacked_statement is not None else parameters,
                duration_ms=duration,
                executemany=stacked_many if stacked_statement is not None else bool(executemany),
                orm=orm,
                driver=resolved_driver,
            )
        except Exception:
            recorder.note_internal_error()

    def handle_error(exception_context):
        try:
            conn = getattr(exception_context, "connection", None)
            started, statement, parameters, executemany = _pop(conn)
            duration = (time.perf_counter() - started) * 1000.0
            if statement is None:
                statement = getattr(exception_context, "statement", None)
                parameters = getattr(exception_context, "parameters", None)
                executemany = bool(getattr(exception_context, "executemany", False))
            if statement is None:
                return
            error = (
                getattr(exception_context, "original_exception", None)
                or getattr(exception_context, "sqlalchemy_exception", None)
                or RuntimeError("database error")
            )
            recorder.record_query(
                statement,
                parameters,
                duration_ms=duration,
                executemany=executemany,
                error=error,
                orm=orm,
                driver=resolved_driver,
            )
        except Exception:
            recorder.note_internal_error()

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "after_cursor_execute", after_cursor_execute)
    event.listen(engine, "handle_error", handle_error)

    def unsubscribe() -> None:
        for name, listener in (
            ("before_cursor_execute", before_cursor_execute),
            ("after_cursor_execute", after_cursor_execute),
            ("handle_error", handle_error),
        ):
            try:
                event.remove(engine, name, listener)
            except Exception:
                pass

    return unsubscribe


def django_execute_wrapper(
    recorder: RuntimeRecorder,
    *,
    orm: str = "django",
    driver: Optional[str] = "django",
) -> Callable[..., Any]:
    """Return a wrapper for ``django.db.connection.execute_wrapper(...)``.

    Usage (inside a request scope)::

        with connection.execute_wrapper(django_execute_wrapper(recorder)):
            list(Order.objects.all()[:10])
    """

    def wrapper(execute, sql, params, many, context):
        start = time.perf_counter()
        try:
            result = execute(sql, params, many, context)
        except BaseException as exc:
            duration = (time.perf_counter() - start) * 1000.0
            try:
                recorder.record_query(
                    sql,
                    None if many else params,
                    duration_ms=duration,
                    executemany=bool(many),
                    error=exc,
                    orm=orm,
                    driver=driver,
                )
            except Exception:
                recorder.note_internal_error()
            raise
        duration = (time.perf_counter() - start) * 1000.0
        try:
            recorder.record_query(
                sql,
                None if many else params,
                duration_ms=duration,
                executemany=bool(many),
                orm=orm,
                driver=driver,
            )
        except Exception:
            recorder.note_internal_error()
        return result

    return wrapper


@contextmanager
def django_instrumentation(
    recorder: RuntimeRecorder,
    connection: Any,
    *,
    orm: str = "django",
) -> Iterator[RuntimeRecorder]:
    """Context manager installing :func:`django_execute_wrapper` on ``connection``."""
    with connection.execute_wrapper(django_execute_wrapper(recorder, orm=orm)):
        yield recorder


def _resolve_endpoint(
    recorder: RuntimeRecorder,
    source: Any,
    endpoint_resolver: Optional[Callable[[Any], Any]],
    method: Optional[str],
) -> tuple[Optional[str], Optional[str], str]:
    endpoint: Optional[str] = None
    origin = "unattributed"
    if endpoint_resolver is not None:
        try:
            resolved = endpoint_resolver(source)
            if isinstance(resolved, tuple) and resolved:
                candidate = resolved[0]
                if len(resolved) > 1 and resolved[1]:
                    method = str(resolved[1]).upper()
            else:
                candidate = resolved
            if isinstance(candidate, str) and candidate.strip():
                endpoint = candidate.strip()
                origin = "framework_route"
        except Exception:
            recorder.note_internal_error()
            endpoint = None
    return endpoint, method, origin


class RuntimeMiddleware:
    """WSGI middleware attributing queries to observed request endpoints.

    * ``endpoint_resolver(environ)`` may return an endpoint template string, a
      ``(endpoint, method)`` tuple, or ``None`` -> provenance
      ``framework_route``.
    * Otherwise the path (query string never read) is templated (ids, UUIDs,
      long hex tokens) -> provenance ``path_template``.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        recorder: RuntimeRecorder,
        *,
        endpoint_resolver: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self.app = app
        self.recorder = recorder
        self.endpoint_resolver = endpoint_resolver

    def _resolve(self, environ: Any) -> tuple[Optional[str], Optional[str], str]:
        raw_method = environ.get("REQUEST_METHOD") if hasattr(environ, "get") else None
        method = str(raw_method).upper() if raw_method else None
        endpoint, method, origin = _resolve_endpoint(
            self.recorder, environ, self.endpoint_resolver, method
        )
        if not endpoint:
            templated = template_path(str(environ.get("PATH_INFO") or ""))
            if templated:
                endpoint = templated
                origin = "path_template"
        return endpoint, method, origin

    def __call__(self, environ: Any, start_response: Callable[..., Any]) -> Any:
        endpoint, method, origin = self._resolve(environ)
        observed = endpoint is not None
        return self._iterate(environ, start_response, endpoint, method, origin, observed)

    def _iterate(
        self,
        environ: Any,
        start_response: Callable[..., Any],
        endpoint: Optional[str],
        method: Optional[str],
        origin: str,
        observed: bool,
    ) -> Iterator[bytes]:
        with self.recorder.request(
            endpoint=endpoint,
            method=method,
            endpoint_source=origin if observed else None,
            mapping_source="observed" if observed else None,
        ) as handle:

            def wrapped_start_response(status, headers, exc_info=None):
                try:
                    handle.set_status(int(str(status).split(" ", 1)[0]))
                except Exception:
                    pass
                return start_response(status, headers, exc_info)

            app_iter = self.app(environ, wrapped_start_response)
            try:
                for chunk in app_iter:
                    yield chunk
            finally:
                close = getattr(app_iter, "close", None)
                if close is not None:
                    close()


class ASGIRuntimeMiddleware:
    """ASGI middleware attributing queries to observed HTTP endpoints.

    Endpoint resolution order: explicit ``endpoint_resolver(scope)`` (string or
    ``(endpoint, method)`` tuple), ASGI ``scope["route"]`` path template
    (``path_format``/``path``), then templated ``scope["path"]``. Non-HTTP
    scopes pass through untouched.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        recorder: RuntimeRecorder,
        *,
        endpoint_resolver: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self.app = app
        self.recorder = recorder
        self.endpoint_resolver = endpoint_resolver

    def _resolve(self, scope: Any) -> tuple[Optional[str], Optional[str], str]:
        raw_method = scope.get("method") if hasattr(scope, "get") else None
        method = str(raw_method).upper() if raw_method else None
        endpoint, method, origin = _resolve_endpoint(
            self.recorder, scope, self.endpoint_resolver, method
        )
        if not endpoint and hasattr(scope, "get"):
            route = scope.get("route")
            if route is not None:
                for attr in ("path_format", "path"):
                    candidate = getattr(route, attr, None)
                    if isinstance(candidate, str) and candidate:
                        endpoint = candidate
                        origin = "framework_route"
                        break
        if not endpoint and hasattr(scope, "get"):
            templated = template_path(str(scope.get("path") or ""))
            if templated:
                endpoint = templated
                origin = "path_template"
        return endpoint, method, origin

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if not hasattr(scope, "get") or scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        endpoint, method, origin = self._resolve(scope)
        observed = endpoint is not None
        with self.recorder.request(
            endpoint=endpoint,
            method=method,
            endpoint_source=origin if observed else None,
            mapping_source="observed" if observed else None,
        ) as handle:

            async def wrapped_send(message: Any) -> None:
                try:
                    if (
                        isinstance(message, dict)
                        and message.get("type") == "http.response.start"
                        and "status" in message
                    ):
                        handle.set_status(message["status"])
                except Exception:
                    self.recorder.note_internal_error()
                await send(message)

            await self.app(scope, receive, wrapped_send)


__all__ = [
    "ASGIRuntimeMiddleware",
    "InstrumentedConnection",
    "InstrumentedCursor",
    "RuntimeMiddleware",
    "django_execute_wrapper",
    "django_instrumentation",
    "instrument_connection",
    "instrument_sqlalchemy",
]
