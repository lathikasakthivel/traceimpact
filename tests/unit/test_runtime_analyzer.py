"""Unit tests for deterministic runtime capture analysis (N+1, correlation)."""

from __future__ import annotations

import pytest

from traceimpact.models.runtime import (
    EndpointSummary,
    QueryEndpointUsage,
    QueryEvent,
    QuerySummary,
    RepeatedPattern,
    RuntimeAnalysis,
    RuntimeCapture,
    RuntimeCaptureMetadata,
    RuntimeRequest,
    RuntimeRequestSummary,
    RuntimeSource,
    operation_label,
)
from traceimpact.runtime.analyzer import analyze_capture
from traceimpact.runtime.recorder import RuntimeRecorder

SQL = "SELECT * FROM orders WHERE customer_id = %s"
SHAPE = SQL
FP = "fp_orders_by_customer"


def _event(
    seq: int,
    *,
    duration: float = 1.0,
    binding: str | None = None,
    sql: str = SQL,
    shape: str | None = None,
    statement_type: str = "select",
    fingerprint: str = FP,
    status: str = "ok",
    error_type: str | None = None,
    executemany: bool = False,
    source: RuntimeSource | None = None,
    rows: int | None = 1,
) -> QueryEvent:
    if binding is None:
        binding = f"binding-{seq}"
    return QueryEvent(
        seq=seq,
        sql=sql,
        fingerprint=fingerprint,
        shape_key=shape if shape is not None else sql,
        statement_type=statement_type,
        bindings=1 if binding else 0,
        binding_key=binding,
        executemany=executemany,
        duration_ms=duration,
        rows=rows,
        status=status,
        error_type=error_type,
        source=source,
    )


def _varying(
    count: int,
    *,
    start: int = 0,
    durations: list[float] | None = None,
    sql: str = SQL,
    shape: str | None = None,
    statement_type: str = "select",
    fingerprint: str = FP,
    status: str = "ok",
    error_type: str | None = None,
    sources: list[RuntimeSource | None] | None = None,
    executemany: bool = False,
) -> list[QueryEvent]:
    events: list[QueryEvent] = []
    for offset in range(count):
        events.append(
            _event(
                start + offset + 1,
                duration=(durations[offset] if durations is not None else 1.0 + offset * 0.0),
                binding=f"binding-{start + offset}",
                sql=sql,
                shape=shape,
                statement_type=statement_type,
                fingerprint=fingerprint,
                status=status if isinstance(status, str) else status[offset],
                error_type=error_type,
                executemany=executemany and offset == 0,
                source=sources[offset] if sources is not None else None,
            )
        )
    return events


def _request(
    index: int,
    queries: list[QueryEvent],
    *,
    endpoint: str | None = "/api/orders/{id}",
    method: str | None = "GET",
    duration: float | None = 100.0,
    status_code: int | None = 200,
    error: bool = False,
    backend: str | None = None,
    mapping_source: str | None = None,
    endpoint_source: str | None = None,
) -> RuntimeRequest:
    if endpoint is None:
        mapping_source = mapping_source or "unattributed"
        endpoint_source = endpoint_source or "unattributed"
    return RuntimeRequest(
        id=f"req_{index}",
        endpoint=endpoint,
        method=method,
        endpoint_source=endpoint_source or ("explicit" if endpoint else "unattributed"),
        mapping_source=mapping_source or ("observed" if endpoint else "unattributed"),
        status_code=status_code,
        duration_ms=duration,
        error=error,
        backend=backend,
        queries=queries,
    )


def _capture(requests: list[RuntimeRequest], **metadata) -> RuntimeCapture:
    defaults = dict(
        service="orders",
        environment="test",
        max_events=10000,
        max_requests=1000,
        sample_rate=1.0,
        capture_source=False,
    )
    defaults.update(metadata)
    return RuntimeCapture(
        id="rtc_test",
        project="demo",
        metadata=RuntimeCaptureMetadata(**defaults),
        requests=requests,
    )


# ---------------------------------------------------------------------------
# Labelling and helper sanity
# ---------------------------------------------------------------------------


def test_operation_label_formats():
    assert operation_label("get", "/api/orders/{id}") == "GET /api/orders/{id}"
    assert operation_label(None, "/api/orders/{id}") == "/api/orders/{id}"
    assert operation_label("post", None) == "POST (unattributed)"
    assert operation_label(None, None) == "(unattributed)"


# ---------------------------------------------------------------------------
# N+1 detection, confidence and quantification
# ---------------------------------------------------------------------------


def test_detects_and_quantifies_n_plus_one_with_evidence_and_correlation():
    events = _varying(6, durations=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
    request = _request(1, events, duration=100.0, backend="customer_orders")
    analysis = analyze_capture(_capture([request]))

    assert isinstance(analysis, RuntimeAnalysis)
    assert analysis.id.startswith("rta_")
    assert analysis.capture_id == "rtc_test"
    assert analysis.project == "demo"
    assert analysis.service == "orders"
    assert analysis.environment == "test"
    assert analysis.summary == (
        "1 request(s), 6 query execution(s), 1 N+1 candidate(s); 21.0 ms observed DB time."
    )
    assert analysis.request_count == 1
    assert analysis.query_count == 6
    assert analysis.total_db_time_ms == 21.0
    assert analysis.total_request_latency_ms == 100.0
    assert analysis.duration_observed_requests == 1
    assert analysis.db_time_share_of_request_latency == 0.21
    assert analysis.thresholds == {
        "min_repetitions": 5,
        "min_distinct_bindings": 2,
        "minimum_variation_ratio": 0.5,
        "high_confidence_variation_ratio": 0.8,
        "sample_rate": 1.0,
        "capture_source": False,
        "max_events": 10000,
        "max_requests": 1000,
    }

    assert len(analysis.nplusone_findings) == 1
    finding = analysis.nplusone_findings[0]
    assert isinstance(finding, RepeatedPattern)
    assert finding.shape_key == SHAPE
    assert finding.fingerprint == FP
    assert finding.sql == SQL
    assert finding.statement_type == "select"
    assert finding.classification == "n_plus_one"
    assert finding.confidence == "high"
    assert finding.occurrences == 1
    assert finding.total_executions == 6
    assert finding.max_executions_per_request == 6
    assert finding.distinct_bindings == 6
    assert finding.max_distinct_bindings_per_request == 6
    assert finding.total_db_time_ms == 21.0
    assert finding.median_db_time_ms == 3.5
    assert finding.redundant_executions == 5
    assert finding.redundant_db_time_ms == 17.5
    assert finding.share_of_db_time == pytest.approx(17.5 / 21.0, abs=0.0001)
    assert finding.endpoints == ["GET /api/orders/{id}"]
    assert finding.sources == []
    assert "up to 6x" in finding.reason
    assert "6 distinct bindings" in finding.reason
    assert "100%" in finding.reason
    assert "N+1" in finding.reason
    assert "5 redundant execution(s)" in finding.explanation
    assert "17.500 ms" in finding.explanation
    assert finding.evidence
    assert any("6x select with 6 distinct binding(s)" in line for line in finding.evidence)
    assert any("n_plus_one/high" in line for line in finding.evidence)
    assert analysis.repeated_patterns == [finding]

    # Endpoint aggregation / request-database correlation.
    assert len(analysis.endpoints) == 1
    endpoint = analysis.endpoints[0]
    assert isinstance(endpoint, EndpointSummary)
    assert endpoint.operation == "GET /api/orders/{id}"
    assert endpoint.endpoint == "/api/orders/{id}"
    assert endpoint.method == "GET"
    assert endpoint.mapping_source == "observed"
    assert endpoint.endpoint_sources == ["explicit"]
    assert endpoint.request_count == 1
    assert endpoint.duration_observed_count == 1
    assert endpoint.request_latency_mean_ms == 100.0
    assert endpoint.request_latency_median_ms == 100.0
    assert endpoint.request_latency_p95_ms == 100.0
    assert endpoint.total_db_time_ms == 21.0
    assert endpoint.db_time_per_request_ms == 21.0
    assert endpoint.db_time_share_of_request_latency == 0.21
    assert endpoint.query_count == 6
    assert endpoint.queries_per_request == 6.0
    assert endpoint.max_queries_per_request == 6
    assert endpoint.nplusone_occurrences == 1
    assert endpoint.redundant_executions == 5
    assert endpoint.redundant_db_time_ms == 17.5
    assert endpoint.redundant_db_time_share == pytest.approx(17.5 / 21.0, abs=0.0001)

    # Query summary and observed query -> endpoint map.
    assert len(analysis.queries) == 1
    query = analysis.queries[0]
    assert isinstance(query, QuerySummary)
    assert query.fingerprint == FP
    assert query.shape_key == SHAPE
    assert query.sql == SQL
    assert query.statement_type == "select"
    assert query.executions == 6
    assert query.requests == 1
    assert query.distinct_bindings == 6
    assert query.total_db_time_ms == 21.0
    assert query.mean_db_time_ms == 3.5
    assert query.max_db_time_ms == 6.0
    assert query.error_count == 0
    assert query.executemany_count == 0
    assert len(query.endpoints) == 1
    assert query.endpoints[0].executions == 6
    assert query.endpoints[0].requests == 1
    assert len(analysis.query_endpoint_map) == 1
    usage = analysis.query_endpoint_map[0]
    assert isinstance(usage, QueryEndpointUsage)
    assert usage.operation == "GET /api/orders/{id}"
    assert usage.mapping_source == "observed"
    assert usage.executions == 6
    assert usage.total_db_time_ms == 21.0

    # Per-request correlation summary.
    assert len(analysis.requests) == 1
    request_summary = analysis.requests[0]
    assert isinstance(request_summary, RuntimeRequestSummary)
    assert request_summary.request_id == "req_1"
    assert request_summary.backend == "customer_orders"
    assert request_summary.operation == "GET /api/orders/{id}"
    assert request_summary.mapping_source == "observed"
    assert request_summary.duration_ms == 100.0
    assert request_summary.db_time_ms == 21.0
    assert request_summary.db_time_share == 0.21
    assert request_summary.query_count == 6
    assert request_summary.redundant_db_time_ms == 17.5
    assert request_summary.nplusone_count == 1
    assert request_summary.status_code == 200
    assert request_summary.error is False

    assert any("Source location capture was disabled" in note for note in analysis.notes)
    assert any("N+1 detection is heuristic" in note for note in analysis.notes)
    assert any("Endpoint attribution uses observed request scopes" in note for note in analysis.notes)


def test_min_repetitions_threshold_and_override():
    capture = _capture([_request(1, _varying(4, durations=[1.0, 2.0, 3.0, 4.0]))])
    default = analyze_capture(capture)
    assert default.nplusone_findings == []
    assert len(default.repeated_patterns) == 1
    pattern = default.repeated_patterns[0]
    assert pattern.classification == "below_threshold"
    assert pattern.confidence == "low"
    assert pattern.occurrences == 1
    assert pattern.total_executions == 4
    assert pattern.max_executions_per_request == 4
    assert pattern.redundant_executions == 0
    assert pattern.redundant_db_time_ms == 0.0
    assert "below the N+1 repetition threshold (min_repetitions=5)" in pattern.reason
    assert default.endpoints[0].nplusone_occurrences == 0
    assert default.endpoints[0].redundant_executions == 0
    assert default.endpoints[0].redundant_db_time_ms == 0.0

    relaxed = analyze_capture(capture, min_repetitions=4)
    assert len(relaxed.nplusone_findings) == 1
    finding = relaxed.nplusone_findings[0]
    assert finding.confidence == "high"
    assert finding.max_executions_per_request == 4
    assert finding.redundant_executions == 3
    # total=10, median=2.5 -> redundant=7.5
    assert finding.redundant_db_time_ms == 7.5
    assert finding.share_of_db_time == 0.75
    assert relaxed.endpoints[0].nplusone_occurrences == 1
    assert relaxed.thresholds["min_repetitions"] == 4


def test_two_event_repeat_is_below_default_threshold_but_visible():
    capture = _capture([_request(1, _varying(2))])
    analysis = analyze_capture(capture)
    assert analysis.nplusone_findings == []
    assert analysis.repeated_patterns[0].classification == "below_threshold"
    assert analysis.repeated_patterns[0].total_executions == 2


def test_repeated_constant_is_excluded_from_n_plus_one_findings():
    events = [
        _event(i + 1, binding="same-constant-binding", duration=1.0)
        for i in range(6)
    ]
    analysis = analyze_capture(_capture([_request(1, events)]))
    assert analysis.nplusone_findings == []
    assert len(analysis.repeated_patterns) == 1
    pattern = analysis.repeated_patterns[0]
    assert pattern.classification == "repeated_constant"
    assert pattern.confidence == "low"
    assert pattern.distinct_bindings == 1
    assert pattern.max_distinct_bindings_per_request == 1
    assert pattern.max_executions_per_request == 6
    assert pattern.redundant_executions == 0
    assert pattern.redundant_db_time_ms == 0.0
    assert "identical bindings" in pattern.reason
    assert "Excluded from N+1 findings" in pattern.explanation
    assert analysis.endpoints[0].nplusone_occurrences == 0
    assert analysis.endpoints[0].redundant_executions == 0


def test_batched_executemany_is_excluded():
    events = _varying(6, executemany=True)
    analysis = analyze_capture(_capture([_request(1, events)]))
    assert analysis.nplusone_findings == []
    pattern = analysis.repeated_patterns[0]
    assert pattern.classification == "batched"
    assert pattern.confidence == "low"
    assert "executemany/batch" in pattern.reason
    assert any("batch/executemany" in line for line in pattern.evidence)
    assert analysis.endpoints[0].nplusone_occurrences == 0
    assert analysis.endpoints[0].redundant_executions == 0
    assert analysis.queries[0].executemany_count == 1


def test_inconclusive_repeats_for_low_variation_and_min_distinct_threshold():
    # 10 executions, 4 distinct bindings -> variation ratio 40% (< 50%).
    low_variation = [
        _event(i + 1, binding=["a", "b", "c", "d", "a", "a", "b", "a", "a", "a"][i])
        for i in range(10)
    ]
    analysis = analyze_capture(_capture([_request(1, low_variation)]))
    assert analysis.nplusone_findings == []
    pattern = analysis.repeated_patterns[0]
    assert pattern.classification == "inconclusive_repeat"
    assert pattern.confidence == "low"
    assert pattern.distinct_bindings == 4
    assert pattern.max_distinct_bindings_per_request == 4
    assert "variation ratio 40% below 50%" in pattern.reason
    assert "Excluded from N+1 findings" in pattern.explanation
    assert analysis.endpoints[0].nplusone_occurrences == 0

    # 6 distinct bindings but min_distinct_bindings=7 -> inconclusive, not N+1.
    six_distinct = _varying(6)
    strict = analyze_capture(_capture([_request(1, six_distinct)]), min_distinct_bindings=7)
    assert strict.nplusone_findings == []
    strict_pattern = strict.repeated_patterns[0]
    assert strict_pattern.classification == "inconclusive_repeat"
    assert "below min_distinct_bindings=7" in strict_pattern.reason
    assert strict.thresholds["min_distinct_bindings"] == 7

    # 6 executions, only 2 distinct bindings (< default min 2? equal 2, ratio 33%).
    two_distinct = [
        _event(i + 1, binding="a" if i < 4 else "b") for i in range(6)
    ]
    two = analyze_capture(_capture([_request(1, two_distinct)]))
    assert two.nplusone_findings == []
    assert two.repeated_patterns[0].classification == "inconclusive_repeat"
    assert two.repeated_patterns[0].max_distinct_bindings_per_request == 2


def test_confidence_high_medium_rules_for_dml_errors_sources_and_ratio():
    # 6 unique + 2 repeated -> 6/8 = 75% variation, so not high confidence.
    repeated = [
        _event(i + 1, binding=f"b{i}" if i < 6 else "b0") for i in range(8)
    ]
    ratio = analyze_capture(_capture([_request(1, repeated)]))
    assert ratio.nplusone_findings[0].confidence == "medium"
    assert ratio.nplusone_findings[0].distinct_bindings == 6
    assert "75%" in ratio.nplusone_findings[0].reason

    dml = _varying(6, statement_type="update", sql="UPDATE orders SET status = %s WHERE id = %s")
    dml_analysis = analyze_capture(_capture([_request(1, dml)]))
    assert dml_analysis.nplusone_findings[0].classification == "n_plus_one"
    assert dml_analysis.nplusone_findings[0].confidence == "medium"
    assert dml_analysis.nplusone_findings[0].statement_type == "update"

    error_events = _varying(6)
    error_events[-1].status = "error"
    error_events[-1].error_type = "OperationalError"
    error_analysis = analyze_capture(_capture([_request(1, error_events)]))
    finding = error_analysis.nplusone_findings[0]
    assert finding.confidence == "medium"
    assert "contains errors" in finding.reason
    assert error_analysis.queries[0].error_count == 1

    sources = [RuntimeSource(file="app/views.py", line=10) for _ in range(4)] + [
        RuntimeSource(file="app/tasks.py", line=20) for _ in range(2)
    ]
    source_events = _varying(6, sources=sources)
    source_analysis = analyze_capture(_capture([_request(1, source_events)]))
    finding = source_analysis.nplusone_findings[0]
    assert finding.confidence == "medium"
    assert "multiple source locations" in finding.reason
    assert finding.sources == ["app/tasks.py:20", "app/views.py:10"]

    consistent = [RuntimeSource(file="app/views.py", line=42, function="list") for _ in range(6)]
    consistent_events = _varying(6, sources=consistent)
    consistent_analysis = analyze_capture(
        _capture([_request(1, consistent_events)], capture_source=True)
    )
    finding = consistent_analysis.nplusone_findings[0]
    assert finding.confidence == "high"
    assert finding.sources == ["app/views.py:42"]
    assert "source: app/views.py:42" in finding.evidence


def test_source_without_line_uses_file_label():
    events = _varying(
        6, sources=[RuntimeSource(file="app/loop.py") for _ in range(6)]
    )
    analysis = analyze_capture(
        _capture([_request(1, events)], capture_source=True)
    )
    finding = analysis.nplusone_findings[0]
    assert finding.confidence == "high"
    assert finding.sources == ["app/loop.py"]


def test_shape_grouping_collapses_in_list_cardinality_from_recorder():
    recorder = RuntimeRecorder(auto_git=False)
    with recorder.request(endpoint="/api/search", method="GET"):
        for size in range(1, 7):
            placeholders = ", ".join(["%s"] * size)
            recorder.record_query(
                f"SELECT * FROM products WHERE id IN ({placeholders})",
                tuple(range(size)),
                duration_ms=float(size),
            )
    capture = recorder.finish()
    events = capture.requests[0].queries
    assert len({event.shape_key for event in events}) == 1
    assert len({event.fingerprint for event in events}) == 6  # cardinality differs before collapse

    analysis = analyze_capture(capture)
    assert len(analysis.queries) == 1
    assert analysis.queries[0].shape_key == "SELECT * FROM products WHERE id IN (%s)"
    assert analysis.queries[0].executions == 6
    assert len(analysis.nplusone_findings) == 1
    finding = analysis.nplusone_findings[0]
    assert finding.classification == "n_plus_one"
    assert finding.confidence == "high"
    assert finding.max_executions_per_request == 6
    assert finding.redundant_executions == 5
    # durations 1..6 -> total 21, median 3.5 -> redundant 17.5
    assert finding.redundant_db_time_ms == 17.5


def test_mixed_shapes_in_one_request_are_classified_independently():
    constant_sql = "SELECT * FROM settings WHERE key = %s"
    constant_events = [
        _event(i + 1, binding="constant-setting", sql=constant_sql, fingerprint="fp_settings")
        for i in range(6)
    ]
    varying_events = _varying(6, start=6)
    request = _request(1, constant_events + varying_events)
    analysis = analyze_capture(_capture([request]))
    assert len(analysis.queries) == 2
    classifications = {p.shape_key: p.classification for p in analysis.repeated_patterns}
    assert classifications == {
        constant_sql: "repeated_constant",
        SQL: "n_plus_one",
    }
    assert len(analysis.nplusone_findings) == 1
    assert analysis.nplusone_findings[0].shape_key == SQL
    endpoint = analysis.endpoints[0]
    assert endpoint.query_count == 12
    assert endpoint.queries_per_request == 12.0
    assert endpoint.nplusone_occurrences == 1
    assert endpoint.redundant_executions == 5
    assert endpoint.redundant_db_time_ms == 5.0  # varying events: 6 * 1ms, median 1ms


def test_events_without_binding_keys_are_not_treated_as_parameter_variation():
    events = [_event(i + 1, binding="") for i in range(6)]
    analysis = analyze_capture(_capture([_request(1, events)]))
    assert analysis.nplusone_findings == []
    assert analysis.repeated_patterns[0].classification == "repeated_constant"
    assert analysis.repeated_patterns[0].distinct_bindings == 0


# ---------------------------------------------------------------------------
# Aggregation across requests and endpoints
# ---------------------------------------------------------------------------


def test_aggregates_patterns_requests_and_endpoints_across_capture():
    # Endpoint A: two requests, both N+1 (durations differ).
    req_a1 = _request(
        1,
        _varying(6, durations=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0]),
        duration=100.0,
        endpoint="/api/orders/{id}",
        method="GET",
        backend="orders_a",
    )
    req_a2 = _request(
        2,
        _varying(6, start=6, durations=[2.0] * 6),
        duration=200.0,
        endpoint="/api/orders/{id}",
        method="GET",
        backend="orders_b",
    )
    # Endpoint B: one N+1 UPDATE request (medium confidence).
    update_sql = "UPDATE inventory SET qty = %s WHERE sku = %s"
    req_b = _request(
        3,
        _varying(
            6,
            durations=[1.0] * 6,
            sql=update_sql,
            statement_type="update",
            fingerprint="fp_inventory_update",
        ),
        duration=50.0,
        endpoint="/api/inventory/sync",
        method="POST",
        backend="sync",
        status_code=202,
    )
    # Endpoint C: 2 constant executions (below threshold, excluded).
    settings_sql = "SELECT * FROM settings WHERE key = %s"
    req_c = _request(
        4,
        [
            _event(1, binding="same", sql=settings_sql, fingerprint="fp_settings"),
            _event(2, binding="same", sql=settings_sql, fingerprint="fp_settings"),
        ],
        duration=None,
        endpoint="/api/health",
        method="GET",
        backend="health",
        status_code=204,
        error=True,
    )
    analysis = analyze_capture(_capture([req_a1, req_a2, req_b, req_c]))

    assert analysis.request_count == 4
    assert analysis.query_count == 20
    assert analysis.total_db_time_ms == 33.0 + 6.0 + 2.0
    assert analysis.duration_observed_requests == 3
    assert analysis.total_request_latency_ms == 350.0
    assert analysis.db_time_share_of_request_latency == pytest.approx(41.0 / 350.0, abs=0.0001)
    assert len(analysis.endpoints) == 3

    endpoints = {e.operation: e for e in analysis.endpoints}
    ep_a = endpoints["GET /api/orders/{id}"]
    assert ep_a.request_count == 2
    assert ep_a.duration_observed_count == 2
    assert ep_a.request_latency_mean_ms == 150.0
    assert ep_a.request_latency_median_ms == 150.0
    assert ep_a.request_latency_p95_ms is not None
    assert 150.0 <= ep_a.request_latency_p95_ms <= 200.0
    assert ep_a.total_db_time_ms == 33.0
    assert ep_a.db_time_per_request_ms == 16.5
    assert ep_a.db_time_share_of_request_latency == pytest.approx(33.0 / 300.0, abs=0.0001)
    assert ep_a.query_count == 12
    assert ep_a.queries_per_request == 6.0
    assert ep_a.max_queries_per_request == 6
    assert ep_a.nplusone_occurrences == 2
    assert ep_a.redundant_executions == 10
    # req1 redundant = 21 - 3.5 = 17.5; req2 redundant = 12 - 2 = 10 -> 27.5
    assert ep_a.redundant_db_time_ms == 27.5
    assert ep_a.redundant_db_time_share == pytest.approx(27.5 / 33.0, abs=0.0001)

    ep_b = endpoints["POST /api/inventory/sync"]
    assert ep_b.mapping_source == "observed"
    assert ep_b.nplusone_occurrences == 1
    assert ep_b.redundant_executions == 5
    assert ep_b.redundant_db_time_ms == 5.0
    assert ep_b.query_count == 6
    assert ep_b.queries_per_request == 6.0
    assert ep_b.request_latency_median_ms == 50.0

    ep_c = endpoints["GET /api/health"]
    assert ep_c.request_count == 1
    assert ep_c.query_count == 2
    assert ep_c.queries_per_request == 2.0
    assert ep_c.nplusone_occurrences == 0
    assert ep_c.redundant_executions == 0
    assert ep_c.redundant_db_time_ms == 0.0
    assert ep_c.duration_observed_count == 0
    assert ep_c.request_latency_median_ms is None
    assert ep_c.request_latency_p95_ms is None
    assert ep_c.db_time_share_of_request_latency is None

    # Findings sorted by redundant DB time (A 27.5 ms, then B 5.0 ms).
    assert [p.shape_key for p in analysis.nplusone_findings] == [SQL, update_sql]
    assert analysis.nplusone_findings[0].redundant_db_time_ms == 27.5
    assert analysis.nplusone_findings[0].occurrences == 2
    assert analysis.nplusone_findings[0].redundant_executions == 10
    assert analysis.nplusone_findings[0].max_executions_per_request == 6
    assert analysis.nplusone_findings[0].distinct_bindings == 12  # 12 unique bindings total
    assert analysis.nplusone_findings[1].confidence == "medium"

    # The below-threshold settings shape is still in the repeated inventory.
    by_shape = {p.shape_key: p for p in analysis.repeated_patterns}
    assert by_shape[settings_sql].classification == "below_threshold"

    # Request summaries preserve correlation + error/status observations.
    summaries = {r.request_id: r for r in analysis.requests}
    assert summaries["req_1"].duration_ms == 100.0
    assert summaries["req_1"].db_time_ms == 21.0
    assert summaries["req_1"].nplusone_count == 1
    assert summaries["req_1"].backend == "orders_a"
    assert summaries["req_4"].duration_ms is None
    assert summaries["req_4"].db_time_share is None
    assert summaries["req_4"].error is True
    assert summaries["req_4"].status_code == 204
    assert summaries["req_4"].nplusone_count == 0

    # Query summaries aggregate executions/bindings across requests.
    queries = {q.shape_key: q for q in analysis.queries}
    orders_query = queries[SQL]
    assert orders_query.executions == 12
    assert orders_query.requests == 2
    assert orders_query.distinct_bindings == 12
    assert orders_query.total_db_time_ms == 33.0
    assert orders_query.mean_db_time_ms == 2.75
    assert orders_query.max_db_time_ms == 6.0
    update_query = queries[update_sql]
    assert update_query.statement_type == "update"
    assert update_query.executions == 6


def test_endpoint_provenance_unattributed_notes_and_query_map():
    sql = "SELECT * FROM items WHERE id = %s"
    req_observed = _request(
        1,
        [_event(1, sql=sql, fingerprint="fp_items", binding="obs")],
        endpoint="/api/items/{id}",
        method="GET",
    )
    req_unattributed = _request(
        2,
        [_event(2, sql=sql, fingerprint="fp_items", binding="unattr")],
        endpoint=None,
        method=None,
        endpoint_source="unattributed",
        mapping_source="unattributed",
    )
    req_flagged = _request(
        3,
        [_event(3, sql=sql, fingerprint="fp_items", binding="flagged")],
        endpoint="/api/items/special",
        method="POST",
        endpoint_source="unattributed",
        mapping_source="unattributed",
    )
    analysis = analyze_capture(_capture([req_observed, req_unattributed, req_flagged]))

    endpoints = {e.operation: e for e in analysis.endpoints}
    assert endpoints["GET /api/items/{id}"].mapping_source == "observed"
    assert endpoints["GET /api/items/{id}"].endpoint_sources == ["explicit"]
    assert endpoints["(unattributed)"].mapping_source == "unattributed"
    assert endpoints["(unattributed)"].endpoint is None
    assert endpoints["(unattributed)"].endpoint_sources == ["unattributed"]
    assert endpoints["POST /api/items/special"].mapping_source == "unattributed"
    assert endpoints["POST /api/items/special"].endpoint_sources == ["unattributed"]

    assert len(analysis.queries) == 1
    query = analysis.queries[0]
    assert query.executions == 3
    assert query.distinct_bindings == 3
    usages = {(u.operation, u.mapping_source): u for u in query.endpoints}
    assert usages[("GET /api/items/{id}", "observed")].executions == 1
    assert usages[("(unattributed)", "unattributed")].executions == 1
    assert usages[("POST /api/items/special", "unattributed")].executions == 1
    assert len(analysis.query_endpoint_map) == 3

    summaries = {r.request_id: r for r in analysis.requests}
    assert summaries["req_2"].operation == "(unattributed)"
    assert summaries["req_2"].mapping_source == "unattributed"
    assert summaries["req_3"].mapping_source == "unattributed"

    notes = "\n".join(analysis.notes)
    assert "2 request(s) had no observed endpoint mapping" in notes


def test_sampling_truncation_source_and_internal_error_notes():
    req = _request(
        1,
        [_event(1, duration=2.0)],
        duration=10.0,
    )
    capture = _capture(
        [req],
        sample_rate=0.5,
        sampled=True,
        capture_source=True,
        requests_observed=5,
        requests_sampled_out=3,
        max_events=100,
        max_requests=10,
        truncated=True,
        dropped_requests=1,
        dropped_events=2,
        internal_errors=2,
        events_recorded=1,
    )
    analysis = analyze_capture(capture)
    notes = "\n".join(analysis.notes)
    assert "Request sampling was active (sample_rate=0.5; 3 of 5 observed request(s)" in notes
    assert "Counts are observed counts, not extrapolated totals" in notes
    assert "dropped 1 request(s), 2 event(s)" in notes
    assert "analysis covers recorded data only" in notes
    assert "Source location capture was disabled" not in notes
    assert "Recorder isolated 2 internal error(s)" in notes
    assert analysis.thresholds["sample_rate"] == 0.5
    assert analysis.thresholds["capture_source"] is True


def test_empty_capture_and_missing_durations():
    empty = analyze_capture(RuntimeCapture(id="rtc_empty"))
    assert empty.summary == "0 request(s), 0 query execution(s), 0 N+1 candidate(s); 0.0 ms observed DB time."
    assert empty.request_count == 0
    assert empty.query_count == 0
    assert empty.total_db_time_ms == 0.0
    assert empty.total_request_latency_ms == 0.0
    assert empty.duration_observed_requests == 0
    assert empty.db_time_share_of_request_latency is None
    assert empty.endpoints == [] and empty.queries == [] and empty.requests == []
    assert empty.nplusone_findings == [] and empty.repeated_patterns == []
    notes = "\n".join(empty.notes)
    assert "Capture contains no recorded requests; analysis is empty." in notes
    assert "Source location capture was disabled" in notes

    req = _request(1, [_event(1, duration=2.0)], duration=None)
    no_duration = analyze_capture(_capture([req]))
    assert no_duration.duration_observed_requests == 0
    assert no_duration.db_time_share_of_request_latency is None
    endpoint = no_duration.endpoints[0]
    assert endpoint.duration_observed_count == 0
    assert endpoint.request_latency_mean_ms is None
    assert endpoint.request_latency_median_ms is None
    assert endpoint.request_latency_p95_ms is None
    assert endpoint.db_time_share_of_request_latency is None
    assert endpoint.db_time_per_request_ms == 2.0
    summary = no_duration.requests[0]
    assert summary.duration_ms is None
    assert summary.db_time_share is None
    assert "No request durations were observed" in "\n".join(no_duration.notes)


def test_zero_duration_request_is_observed_but_share_is_unavailable():
    capture = _capture([_request(1, [_event(1, duration=2.0)], duration=0.0)])
    analysis = analyze_capture(capture)
    assert analysis.duration_observed_requests == 1
    assert analysis.total_request_latency_ms == 0.0
    assert analysis.db_time_share_of_request_latency is None
    endpoint = analysis.endpoints[0]
    assert endpoint.duration_observed_count == 1
    assert endpoint.request_latency_median_ms == 0.0
    assert endpoint.db_time_share_of_request_latency is None
    assert analysis.requests[0].db_time_share is None


def test_request_error_and_query_error_are_reported():
    request = _request(
        1,
        [_event(1, status="error", error_type="OperationalError")],
        status_code=500,
        error=True,
    )
    analysis = analyze_capture(_capture([request]))
    assert analysis.requests[0].error is True
    assert analysis.requests[0].status_code == 500
    assert analysis.queries[0].error_count == 1
    assert analysis.endpoints[0].nplusone_occurrences == 0


def test_analysis_is_deterministic_except_generated_id_and_timestamp():
    capture = _capture(
        [
            _request(1, _varying(6, durations=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0])),
            _request(
                2,
                _varying(4, durations=sorted([2.0] * 4)),
                endpoint="/api/other",
                method="POST",
            ),
        ]
    )
    first = analyze_capture(capture).model_dump()
    second = analyze_capture(capture).model_dump()
    for key in ("id", "created_at"):
        first.pop(key)
        second.pop(key)
    assert first == second
    assert first["nplusone_findings"][0]["redundant_db_time_ms"] == 17.5


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_repetitions": 1},
        {"min_repetitions": 0},
        {"min_repetitions": -3},
        {"min_distinct_bindings": 1},
        {"min_distinct_bindings": 0},
        {"min_distinct_bindings": -1},
    ],
)
def test_invalid_thresholds_raise(kwargs):
    with pytest.raises(ValueError):
        analyze_capture(RuntimeCapture(id="rtc_empty"), **kwargs)
