"""Unit tests for the privacy-preserving runtime recorder and pure helpers."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from traceimpact.config import Config, RuntimeConfig
from traceimpact.models.runtime import RuntimeSource
from traceimpact.runtime.recorder import (
    RuntimeRecorder,
    canonical_params_json,
    collapse_in_lists,
    fallback_normalize_sql,
    parameter_count,
    recorder_from_config,
    shape_key_for_normalized,
    shape_key_for_sql,
    statement_type_for_normalized,
    template_path,
)


def _capture_single(sql, params=None, **kwargs):
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x", method="GET"):
        recorder.record_query(sql, params, **kwargs)
    capture = recorder.finish()
    return recorder, capture, capture.requests[0].queries[0]


# ---------------------------------------------------------------------------
# SQL normalisation and privacy helpers
# ---------------------------------------------------------------------------


def test_sql_literals_comments_and_placeholders_are_normalized_away():
    _, capture, event = _capture_single(
        "/* tenant secret */ SELECT * FROM customers "
        "WHERE email = 'alice@example.com' AND id IN (10, 20, 30) -- tail",
    )
    assert "alice" not in event.sql
    assert "10" not in event.sql and "20" not in event.sql
    assert "secret" not in event.sql.lower()
    assert event.sql.startswith("SELECT * FROM customers")
    assert event.sql.count("%s") == 4
    assert event.shape_key == "SELECT * FROM customers WHERE email = %s AND id IN (%s)"
    assert event.statement_type == "select"
    payload = capture.model_dump_json()
    assert "alice@example.com" not in payload
    assert "/* tenant secret */" not in payload


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders WHERE customer_id = %s",
        "SELECT * FROM orders WHERE customer_id = %(cid)s",
        "SELECT * FROM orders WHERE customer_id = ?",
        "SELECT * FROM orders WHERE customer_id = $1",
        "SELECT * FROM orders WHERE customer_id = :cid",
    ],
)
def test_placeholder_styles_normalize_to_one_logical_shape(sql):
    _, _, event = _capture_single(sql)
    assert event.sql == "SELECT * FROM orders WHERE customer_id = %s"
    assert event.shape_key == event.sql

    _, _, reference = _capture_single("SELECT * FROM orders WHERE customer_id = %s")
    assert event.fingerprint == reference.fingerprint


def test_dollar_quoted_literal_is_never_stored_raw():
    secret = "dollar-quoted-secret-value"
    _, capture, event = _capture_single(f"SELECT $tag${secret}$tag$ AS value")
    assert secret not in event.sql
    assert secret not in capture.model_dump_json()
    assert "%s" in event.sql


def test_hardened_fallback_redacts_literals_numbers_and_placeholders():
    raw = (
        "/* comment secret */ SELECT 'quoted-secret', 12345, $tag$dollar-secret$tag$, "
        "email = 'bob@example.com', id = $1 WHERE x = :named -- trailing secret"
    )
    normalized = fallback_normalize_sql(raw)
    assert normalized == normalized.lower()
    assert normalized.startswith("select %s")
    for secret in (
        "comment secret",
        "quoted-secret",
        "12345",
        "dollar-secret",
        "bob@example.com",
        "trailing secret",
    ):
        assert secret not in normalized
    assert "?" not in normalized and ":named" not in normalized and "$1" not in normalized


def test_unparseable_sql_falls_back_to_hardened_normalization(monkeypatch):
    def broken(_sql):
        raise ValueError("parser unavailable")

    monkeypatch.setattr("traceimpact.runtime.recorder._normalize_strict", broken)
    _, capture, event = _capture_single(
        "SELECT * FROM weird WHERE token = 'top-secret-value' AND n = 987654"
    )
    assert "top-secret-value" not in event.sql
    assert "987654" not in event.sql
    assert "%s" in event.sql
    assert "top-secret-value" not in capture.model_dump_json()
    assert event.statement_type == "select"


def test_repeated_sql_reuses_normalization_cache_without_retaining_raw_sql(monkeypatch):
    from traceimpact.runtime import recorder as recorder_module

    recorder_module._NORMALIZATION_CACHE.clear()
    calls = []
    original = recorder_module._normalize_strict

    def counting(sql):
        calls.append(sql)
        return original(sql)

    monkeypatch.setattr(recorder_module, "_normalize_strict", counting)
    first = recorder_module._normalize_sql_safe(
        "SELECT * FROM customers WHERE email = 'first-secret@example.com'"
    )
    second = recorder_module._normalize_sql_safe(
        "SELECT * FROM customers WHERE email = 'first-secret@example.com'"
    )
    third = recorder_module._normalize_sql_safe(
        "SELECT * FROM orders WHERE email = 'second-secret@example.com'"
    )
    assert first == second
    assert calls == [
        "SELECT * FROM customers WHERE email = 'first-secret@example.com'",
        "SELECT * FROM orders WHERE email = 'second-secret@example.com'",
    ]
    # Only normalised SQL and SHA-256 digests are held, never raw literals.
    assert "first-secret@example.com" not in repr(recorder_module._NORMALIZATION_CACHE)
    assert first[0] != third[0]
    recorder_module._NORMALIZATION_CACHE.clear()


def test_collapse_in_lists_handles_placeholder_styles_and_shape_keys():
    assert collapse_in_lists("select * from t where id in (%s, %s, %s) and x = %s") == (
        "select * from t where id IN (%s) and x = %s"
    )
    assert collapse_in_lists("select * from t where id in (?, ?)") == (
        "select * from t where id IN (%s)"
    )
    assert collapse_in_lists("select * from t where id in (%s)") == (
        "select * from t where id IN (%s)"
    )
    assert shape_key_for_normalized(" SELECT * FROM t WHERE id IN (%s,%s) ") == (
        "SELECT * FROM t WHERE id IN (%s)"
    )
    assert shape_key_for_sql("SELECT * FROM t WHERE id IN (1, 2, 3)") == (
        "SELECT * FROM t WHERE id IN (%s)"
    )
    assert shape_key_for_sql("SELECT 'secret' FROM t WHERE id IN (1, 2)") == (
        "SELECT %s FROM t WHERE id IN (%s)"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT $tag$hidden-dollar$tag$",
        "SELECT $$hidden-double-dollar$$",
        "SELECT E'hidden-escape\\\\n'",
        "SELECT B'101010'",
        "SELECT X'deadbeef'",
        "SELECT U&'hidden-unicode'",
        "SELECT N'hidden-national'",
        "SELECT 'hidden-plain'",
        "SELECT 987654321",
    ],
)
def test_all_literal_node_types_are_redacted_in_strict_normalization(sql):
    _, capture, event = _capture_single(sql)
    for hidden in ("hidden", "deadbeef", "101010", "987654321"):
        assert hidden not in event.sql
        assert hidden not in capture.model_dump_json()
    assert "%s" in event.sql


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT 1", "select"),
        ("(SELECT 1)", "select"),
        ("INSERT INTO t VALUES (%s)", "insert"),
        ("UPDATE t SET a = %s", "update"),
        ("DELETE FROM t WHERE id = %s", "delete"),
        ("WITH c AS (SELECT 1) SELECT * FROM c", "select"),
        ("WITH RECURSIVE c AS (SELECT 1) SELECT * FROM c", "select"),
        ("WITH c AS (SELECT 1) INSERT INTO t SELECT * FROM c", "insert"),
        ("WITH c AS (SELECT 1) UPDATE t SET a = 1", "update"),
        ("WITH c AS (SELECT 1) DELETE FROM t", "delete"),
        ("WITH c AS (SELECT 1) MERGE INTO t USING c ON true WHEN MATCHED THEN DELETE", "other"),
        ("VALUES (1)", "other"),
        ("DROP TABLE t", "other"),
    ],
)
def test_statement_type_classification(sql, expected):
    assert statement_type_for_normalized(sql.lower()) == expected


def test_template_path_masks_volatile_segments_and_query_string():
    assert template_path(None) is None
    assert template_path("") is None
    assert template_path("/") == "/"
    assert template_path("/api/orders/123") == "/api/orders/{id}"
    assert (
        template_path("/api/orders/123/?token=secret&email=a@b.com#frag")
        == "/api/orders/{id}"
    )
    assert (
        template_path("/api/sessions/550e8400-e29b-41d4-a716-446655440000/items")
        == "/api/sessions/{uuid}/items"
    )
    assert template_path("/objects/deadbeef1234") == "/objects/{hex}"
    # All-letter tokens are not masked (conservative: avoids hiding real names).
    assert template_path("/objects/deadbeef") == "/objects/deadbeef"
    assert template_path("api/orders/7") == "/api/orders/{id}"
    assert template_path("/api/orders/7/") == "/api/orders/{id}"


def test_canonical_params_json_is_deterministic_and_never_uses_repr():
    a = canonical_params_json({"b": 1, "a": ["x", None, True]})
    b = canonical_params_json({"a": ["x", None, True], "b": 1})
    assert a == b
    assert "x" in a  # canonical form is transient HMAC input only

    class Hostile:
        def __repr__(self):
            raise RuntimeError("repr must not be called")

        def __str__(self):
            raise RuntimeError("str must not be called")

    encoded = canonical_params_json({"obj": Hostile()})
    assert "Hostile" in encoded
    assert "RuntimeError" not in encoded
    assert parameter_count(None) == 0
    assert parameter_count({"a": 1, "b": 2}) == 2
    assert parameter_count((1, 2, 3)) == 3
    assert parameter_count(5) == 1


# ---------------------------------------------------------------------------
# Request scope, attribution and binding identity
# ---------------------------------------------------------------------------


def test_request_scope_collects_queries_metadata_and_observed_endpoint():
    recorder = RuntimeRecorder(
        project="orders-app",
        service="orders",
        environment="test",
        app_version="1.2.3",
        git_commit="abc123",
        git_branch="main",
        framework="wsgi",
        orm="sqlalchemy",
        driver="postgresql",
        auto_git=False,
    )
    with recorder.request(
        endpoint="/api/orders/{id}",
        method="get",
        endpoint_source="framework_route",
        backend="order_detail",
        attributes={"tenant": "acme"},
    ) as handle:
        handle.set_status(201)
        recorder.record_query(
            "SELECT * FROM orders WHERE id = %s",
            (42,),
            duration_ms=1.25,
            rows=1,
            orm="sqlalchemy",
            driver="postgresql",
        )
        recorder.record_query("UPDATE orders SET seen = true WHERE id = %s", (42,), duration_ms=0.5)

    capture = recorder.finish()
    assert capture.schema_version == 1
    assert capture.id.startswith("rtc_")
    assert capture.project == "orders-app"
    meta = capture.metadata
    assert meta.service == "orders"
    assert meta.environment == "test"
    assert meta.app_version == "1.2.3"
    assert meta.git_commit == "abc123"
    assert meta.git_branch == "main"
    assert meta.framework == "wsgi"
    assert meta.orm == "sqlalchemy"
    assert meta.driver == "postgresql"
    assert meta.python_version
    assert meta.platform
    assert meta.capture_source is False
    assert meta.requests_observed == 1
    assert meta.requests_sampled_out == 0
    assert meta.events_recorded == 2
    assert meta.truncated is False
    assert meta.internal_errors == 0
    assert meta.sampled is False
    assert meta.finished_at is not None

    assert len(capture.requests) == 1
    request = capture.requests[0]
    assert request.id.startswith("req_")
    assert request.endpoint == "/api/orders/{id}"
    assert request.method == "GET"
    assert request.endpoint_source == "framework_route"
    assert request.mapping_source == "observed"
    assert request.backend == "order_detail"
    assert request.attributes == {"tenant": "acme"}
    assert request.status_code == 201
    assert request.duration_ms is not None and request.duration_ms >= 0
    assert request.error is False
    assert [q.seq for q in request.queries] == [1, 2]
    first = request.queries[0]
    assert first.sql == "SELECT * FROM orders WHERE id = %s"
    assert first.rows == 1
    assert first.duration_ms == 1.25
    assert first.orm == "sqlalchemy"
    assert first.driver == "postgresql"
    assert first.bindings == 1
    assert first.status == "ok" and first.error_type is None
    assert request.queries[1].statement_type == "update"
    assert request.queries[1].bindings == 1


def test_endpoint_provenance_defaults_and_unattributed_requests():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/explicit"):
        recorder.record_query("SELECT 1")
    with recorder.request():
        recorder.record_query("SELECT 2")
    with recorder.request(
        endpoint="/forced", method="GET", mapping_source="unattributed", endpoint_source="path_template"
    ):
        recorder.record_query("SELECT 3")
    capture = recorder.finish()
    first, second, third = capture.requests
    assert (first.endpoint_source, first.mapping_source) == ("explicit", "observed")
    assert (second.endpoint_source, second.mapping_source) == ("unattributed", "unattributed")
    assert (third.endpoint_source, third.mapping_source) == ("unattributed", "unattributed")
    assert third.endpoint == "/forced"


def test_nested_request_scopes_reuse_the_outer_request():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/outer", method="POST") as outer:
        recorder.record_query("SELECT 1")
        with recorder.request(endpoint="/inner", method="GET") as inner:
            assert inner.nested is True
            assert inner.id == outer.id
            recorder.record_query("SELECT 2")
        recorder.record_query("SELECT 3")
    capture = recorder.finish()
    assert capture.metadata.requests_observed == 1
    assert capture.metadata.events_recorded == 3
    assert len(capture.requests) == 1
    request = capture.requests[0]
    assert request.endpoint == "/outer" and request.method == "POST"
    assert [q.seq for q in request.queries] == [1, 2, 3]


def test_request_exception_marks_error_and_propagates_unchanged():
    recorder = RuntimeRecorder(auto_git=False)

    class AppFailure(RuntimeError):
        pass

    with pytest.raises(AppFailure, match="outer failure"):
        with recorder.request(endpoint="/boom", method="GET") as handle:
            handle.set_status(500)
            recorder.record_query("SELECT 1")
            raise AppFailure("outer failure")

    capture = recorder.finish()
    request = capture.requests[0]
    assert request.error is True
    assert request.status_code == 500
    assert request.duration_ms is not None
    assert len(request.queries) == 1
    assert "outer failure" not in capture.model_dump_json()


def test_unscoped_queries_become_single_event_unattributed_requests():
    recorder = RuntimeRecorder(auto_git=False)
    recorder.record_query("SELECT 1")
    recorder.record_query("SELECT 2")
    capture = recorder.finish()
    assert capture.metadata.requests_observed == 2
    assert capture.metadata.events_recorded == 2
    assert len(capture.requests) == 2
    for index, request in enumerate(capture.requests):
        assert request.endpoint is None
        assert request.mapping_source == "unattributed"
        assert request.endpoint_source == "unattributed"
        assert request.duration_ms is None
        assert len(request.queries) == 1
        assert request.queries[0].seq == index + 1
        assert request.queries[0].shape_key.startswith("SELECT %s")


def test_binding_keys_are_opaque_stable_within_capture_and_vary_with_params():
    recorder = RuntimeRecorder(auto_git=False)
    secret = "hunter2-secret-value"
    with recorder.request(endpoint="/orders"):
        for params in (
            {"customer": secret, "limit": 10},
            {"limit": 10, "customer": secret},
            {"customer": "other", "limit": 10},
            (1, 2),
            (1, 2),
        ):
            recorder.record_query("SELECT * FROM orders WHERE customer = %s LIMIT %s", params)
    capture = recorder.finish()
    events = capture.requests[0].queries
    assert events[0].binding_key
    assert len(events[0].binding_key) == 16
    assert events[0].binding_key == events[1].binding_key  # mapping order canonicalized
    assert events[0].binding_key != events[2].binding_key
    assert events[3].binding_key == events[4].binding_key
    assert events[0].binding_key != events[3].binding_key
    payload = capture.model_dump_json()
    assert secret not in payload
    assert "hunter2" not in payload
    assert all(secret not in json.dumps(request.queries[0].model_dump()) for request in capture.requests)


def test_qmark_and_format_params_with_equivalent_params_share_binding_identity():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x"):
        recorder.record_query("SELECT * FROM t WHERE id = %s", (7,))
        recorder.record_query("SELECT * FROM t WHERE id = %s", [7])
        recorder.record_query("SELECT * FROM t WHERE id = %s", {"id": 7})
    events = recorder.finish().requests[0].queries
    assert events[0].binding_key == events[1].binding_key
    assert events[0].binding_key != events[2].binding_key
    assert events[0].bindings == 1 and events[2].bindings == 1


def test_error_records_only_exception_class_name_never_message():
    recorder = RuntimeRecorder(auto_git=False)

    class SensitiveDriverError(Exception):
        pass

    with recorder.request(endpoint="/err"):
        recorder.record_query(
            "SELECT * FROM accounts WHERE token = 'token-literal' AND id = %s",
            ("param-secret",),
            error=SensitiveDriverError("password=param-secret token-literal"),
        )
    capture = recorder.finish()
    event = capture.requests[0].queries[0]
    assert event.status == "error"
    assert event.error_type == "SensitiveDriverError"
    payload = capture.model_dump_json()
    assert "param-secret" not in payload
    assert "token-literal" not in payload
    assert "password=" not in payload

    # Non-exception error markers degrade to a generic class name.
    recorder2 = RuntimeRecorder(auto_git=False)
    with recorder2.request(endpoint="/err"):
        recorder2.record_query("SELECT 1", error="not-an-exception-secret")  # type: ignore[arg-type]
    event2 = recorder2.finish().requests[0].queries[0]
    assert event2.status == "error" and event2.error_type == "Error"


def test_invalid_timing_values_are_clamped_to_zero():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x"):
        for value in (-5.0, float("nan"), float("inf")):
            recorder.record_query("SELECT 1", duration_ms=value)
    queries = recorder.finish().requests[0].queries
    assert [q.duration_ms for q in queries] == [0.0, 0.0, 0.0]


# ---------------------------------------------------------------------------
# Bounds, sampling, source capture, finish semantics and failure isolation
# ---------------------------------------------------------------------------


def test_max_events_bounds_capture_and_marks_truncation():
    recorder = RuntimeRecorder(max_events=3, auto_git=False)
    with recorder.request(endpoint="/x"):
        for _ in range(5):
            recorder.record_query("SELECT 1")
    capture = recorder.finish()
    assert [q.seq for q in capture.requests[0].queries] == [1, 2, 3]
    assert capture.metadata.events_recorded == 3
    assert capture.metadata.dropped_events == 2
    assert capture.metadata.truncated is True


def test_max_requests_bounds_capture_and_events_metadata_counts_saved_events():
    recorder = RuntimeRecorder(max_requests=2, auto_git=False)
    for i in range(4):
        with recorder.request(endpoint=f"/x/{i}"):
            recorder.record_query("SELECT 1")
    capture = recorder.finish()
    assert len(capture.requests) == 2
    assert capture.metadata.requests_observed == 4
    assert capture.metadata.events_recorded == 2
    assert capture.metadata.dropped_requests == 2
    assert capture.metadata.dropped_events == 0
    assert capture.metadata.truncated is True


def test_zero_sample_rate_skips_capture_and_queries_without_building():
    recorder = RuntimeRecorder(sample_rate=0.0, auto_git=False)
    with recorder.request(endpoint="/x") as handle:
        assert handle.sampled is False
        recorder.record_query("SELECT 1")
    recorder.record_query("SELECT 2")
    capture = recorder.finish()
    assert capture.requests == []
    assert capture.metadata.requests_observed == 2
    assert capture.metadata.requests_sampled_out == 2
    assert capture.metadata.events_recorded == 0
    assert capture.metadata.sampled is True
    assert capture.metadata.sample_rate == 0.0


def test_sampling_is_seeded_reproducible_and_observed_not_extrapolated():
    def run(seed):
        recorder = RuntimeRecorder(sample_rate=0.5, sampling_seed=seed, auto_git=False)
        for i in range(30):
            with recorder.request(endpoint=f"/x/{i}"):
                recorder.record_query("SELECT 1")
        capture = recorder.finish()
        return capture

    first = run(20241223)
    second = run(20241223)
    other = run(7)
    captured = [r.endpoint for r in first.requests]
    assert captured == [r.endpoint for r in second.requests]
    assert [r.endpoint for r in other.requests] != captured
    assert 0 < len(first.requests) < 30
    assert first.metadata.requests_observed == 30
    assert first.metadata.requests_sampled_out == 30 - len(first.requests)
    assert first.metadata.events_recorded == len(first.requests)
    assert first.metadata.sampled is True


def test_explicit_sample_override_wins_over_rate():
    recorder = RuntimeRecorder(sample_rate=0.0, auto_git=False)
    with recorder.request(endpoint="/forced-in", sample=True):
        recorder.record_query("SELECT 1")
    with recorder.request(endpoint="/forced-out", sample=False):
        recorder.record_query("SELECT 2")
    capture = recorder.finish()
    assert [r.endpoint for r in capture.requests] == ["/forced-in"]
    assert capture.metadata.requests_observed == 2
    assert capture.metadata.requests_sampled_out == 1


def test_source_capture_is_off_by_default_and_captures_relative_location_when_enabled():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/off"):
        recorder.record_query("SELECT 1")
    assert recorder.finish().requests[0].queries[0].source is None

    enabled = RuntimeRecorder(capture_source=True, auto_git=False)
    with enabled.request(endpoint="/on"):
        enabled.record_query("SELECT 1")
    source = enabled.finish().requests[0].queries[0].source
    assert source is not None
    assert source.file.endswith("test_runtime_recorder.py")
    assert "\\" not in source.file
    assert source.line and source.line > 0
    assert source.function


def test_explicit_source_is_kept_even_when_source_capture_disabled():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x"):
        recorder.record_query(
            "SELECT 1", source=RuntimeSource(file="app/views.py", line=12, function="index")
        )
    source = recorder.finish().requests[0].queries[0].source
    assert source is not None
    assert (source.file, source.line, source.function) == ("app/views.py", 12, "index")


def test_finish_is_idempotent_returns_copies_and_stops_recording():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x"):
        recorder.record_query("SELECT 1")
    first = recorder.finish()
    first.requests[0].queries[0].sql = "MUTATED"
    second = recorder.finish()
    assert second.requests[0].queries[0].sql == "SELECT %s"
    assert first.id == second.id

    with recorder.request(endpoint="/late"):
        recorder.record_query("SELECT 2")
    recorder.record_query("SELECT 3")
    third = recorder.finish()
    assert len(third.requests) == 1
    assert third.metadata.events_recorded == 1


def test_recorder_from_config_uses_runtime_section_and_overrides():
    config = Config(
        project="cfg-project",
        runtime=RuntimeConfig(
            service="cfg-service",
            environment="staging",
            sample_rate=0.25,
            max_events=7,
            max_requests=4,
            capture_source=True,
            min_repetitions=6,
            min_distinct_bindings=3,
        ),
    )
    recorder = recorder_from_config(
        config, orm="sqlalchemy", driver="postgresql", framework="wsgi", auto_git=False
    )
    assert recorder.capture_id == ""
    capture = recorder.finish()
    assert capture.project == "cfg-project"
    assert capture.metadata.service == "cfg-service"
    assert capture.metadata.environment == "staging"
    assert capture.metadata.sample_rate == 0.25
    assert capture.metadata.max_events == 7
    assert capture.metadata.max_requests == 4
    assert capture.metadata.capture_source is True
    assert capture.metadata.orm == "sqlalchemy"
    assert capture.metadata.driver == "postgresql"
    assert capture.metadata.framework == "wsgi"


def test_recorder_constructor_validates_limits():
    with pytest.raises(ValueError):
        RuntimeRecorder(sample_rate=1.5)
    with pytest.raises(ValueError):
        RuntimeRecorder(max_events=0)
    with pytest.raises(ValueError):
        RuntimeRecorder(max_requests=0)


def test_recorder_failure_is_isolated_and_counted(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("recorder internal failure")

    monkeypatch.setattr("traceimpact.runtime.recorder._normalize_sql_safe", broken)
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x"):
        # Must not raise into application code.
        recorder.record_query("SELECT 1")
    capture = recorder.finish()
    assert capture.requests[0].queries == []
    assert capture.metadata.internal_errors >= 1


def test_sampling_failure_yields_inert_null_scope_and_propagates_app_code(monkeypatch):
    recorder = RuntimeRecorder(sample_rate=0.5, auto_git=False)
    monkeypatch.setattr(recorder._rng, "random", lambda: (_ for _ in ()).throw(ValueError("rng")))
    with recorder.request(endpoint="/x") as handle:
        assert handle.sampled is False
        assert handle.id is None
        handle.set_status(200)
        handle.set_endpoint("/ignored")
        recorder.record_query("SELECT 1")
    capture = recorder.finish()
    assert capture.requests == []
    assert capture.metadata.internal_errors == 2


def test_bad_status_code_is_isolated():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/x") as handle:
        handle.set_status("not-an-int")  # type: ignore[arg-type]
    capture = recorder.finish()
    assert capture.requests[0].status_code is None
    assert capture.metadata.internal_errors == 1


def test_auto_git_metadata_is_attached_when_available(monkeypatch):
    import traceimpact.git_utils as git_utils

    monkeypatch.setattr(git_utils, "current_commit", lambda: "deadbeef")
    monkeypatch.setattr(git_utils, "current_branch", lambda: "main")
    recorder = RuntimeRecorder(auto_git=True)
    capture = recorder.finish()
    assert capture.metadata.git_commit == "deadbeef"
    assert capture.metadata.git_branch == "main"


def test_git_metadata_failure_is_ignored(monkeypatch):
    import traceimpact.git_utils as git_utils

    def broken():
        raise RuntimeError("no git")

    monkeypatch.setattr(git_utils, "current_commit", broken)
    monkeypatch.setattr(git_utils, "current_branch", broken)
    recorder = RuntimeRecorder(auto_git=True)
    capture = recorder.finish()
    assert capture.metadata.git_commit is None
    assert capture.id.startswith("rtc_")


# ---------------------------------------------------------------------------
# Concurrency isolation
# ---------------------------------------------------------------------------


def test_threads_keep_request_scopes_and_events_isolated():
    recorder = RuntimeRecorder(max_events=100, auto_git=False)
    barrier = threading.Barrier(4)

    def worker(index: int) -> None:
        with recorder.request(endpoint="/workers/{id}", method="GET", backend=f"worker-{index}"):
            recorder.record_query(
                "SELECT * FROM jobs WHERE id = %s", (index,), duration_ms=1.0
            )
            barrier.wait(timeout=5)
            recorder.record_query(
                "SELECT * FROM jobs WHERE id = %s", (index + 1000,), duration_ms=1.0
            )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))

    capture = recorder.finish()
    assert capture.metadata.requests_observed == 4
    assert capture.metadata.events_recorded == 8
    assert capture.metadata.internal_errors == 0
    assert len(capture.requests) == 4
    assert sorted(r.backend for r in capture.requests) == [f"worker-{i}" for i in range(4)]
    assert sorted(q.seq for r in capture.requests for q in r.queries) == list(range(1, 9))
    for request in capture.requests:
        index = int(request.backend.split("-")[1])
        assert len(request.queries) == 2
        assert request.queries[0].shape_key == request.queries[1].shape_key
        # Query events never leak between request objects: two executions of
        # the same worker's statement shape with distinct params share keys.
        assert len(request.queries) == 2
        assert request.queries[0].binding_key != request.queries[1].binding_key
        assert request.queries[0].seq in range(1, 9)
        assert request.queries[1].seq in range(1, 9)
        assert request.backend == f"worker-{index}"


def test_async_tasks_keep_request_scopes_isolated():
    recorder = RuntimeRecorder(max_events=100, auto_git=False)

    async def worker(index: int) -> None:
        with recorder.request(endpoint="/async/{id}", backend=f"task-{index}"):
            recorder.record_query("SELECT * FROM a WHERE id = %s", (index,))
            await asyncio.sleep(0)
            recorder.record_query("SELECT * FROM a WHERE id = %s", (index + 100,))

    async def run() -> None:
        await asyncio.gather(*(worker(i) for i in range(3)))

    asyncio.run(run())
    capture = recorder.finish()
    assert capture.metadata.requests_observed == 3
    assert capture.metadata.events_recorded == 6
    assert len(capture.requests) == 3
    assert sorted(r.backend for r in capture.requests) == ["task-0", "task-1", "task-2"]
    for request in capture.requests:
        assert len(request.queries) == 2
        assert len({q.binding_key for q in request.queries}) == 2


def test_unscoped_concurrent_queries_are_bounded_and_not_grouped():
    recorder = RuntimeRecorder(max_events=10, auto_git=False)

    def worker(index: int) -> None:
        recorder.record_query("SELECT * FROM t WHERE id = %s", (index,))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(20)))

    capture = recorder.finish()
    assert capture.metadata.requests_observed == 10
    assert len(capture.requests) == 10  # max_requests default is 1000; max_events is 10
    assert capture.metadata.events_recorded == 10
    assert capture.metadata.dropped_events == 10
    assert capture.metadata.truncated is True
