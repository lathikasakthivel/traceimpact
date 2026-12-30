"""Unit tests for evidence-graded before/after runtime comparison."""

from __future__ import annotations

import pytest

from traceimpact.models.runtime import (
    QueryEvent,
    RuntimeCapture,
    RuntimeCaptureMetadata,
    RuntimeRequest,
)
from traceimpact.runtime.compare import compare_captures

SQL = "SELECT * FROM order_items WHERE order_id = %s"


def _request(
    index: int,
    query_count: int,
    *,
    endpoint: str = "/api/orders/{id}",
    method: str = "GET",
    duration: float | None = 100.0,
    query_duration: float = 1.0,
    varying: bool = False,
    sql: str = SQL,
    fingerprint: str = "fp_order_items",
) -> RuntimeRequest:
    events: list[QueryEvent] = []
    for seq in range(1, query_count + 1):
        binding = f"binding-{index}-{seq}" if varying else "constant-binding"
        events.append(
            QueryEvent(
                seq=seq,
                sql=sql,
                fingerprint=fingerprint,
                shape_key=sql,
                statement_type="select",
                bindings=1,
                binding_key=binding,
                duration_ms=query_duration,
                rows=1,
            )
        )
    return RuntimeRequest(
        id=f"req_{index}",
        endpoint=endpoint,
        method=method,
        endpoint_source="explicit",
        mapping_source="observed",
        status_code=200,
        duration_ms=duration,
        queries=events,
    )


def _capture(
    counts: list[int],
    *,
    durations: list[float | None] | None = None,
    query_duration: float = 1.0,
    varying: bool = False,
    endpoint: str = "/api/orders/{id}",
    method: str = "GET",
    sql: str = SQL,
    fingerprint: str = "fp_order_items",
    start_index: int = 1,
    **metadata,
) -> RuntimeCapture:
    if durations is None:
        durations = [100.0] * len(counts)
    requests = [
        _request(
            start_index + offset,
            count,
            endpoint=endpoint,
            method=method,
            duration=durations[offset],
            query_duration=query_duration,
            varying=varying,
            sql=sql,
            fingerprint=fingerprint,
        )
        for offset, count in enumerate(counts)
    ]
    meta = RuntimeCaptureMetadata(**metadata)
    return RuntimeCapture(
        id=f"rtc_cmp_{start_index}",
        project="runtime-compare",
        metadata=meta,
        requests=requests,
    )


def _endpoint(report):
    assert len(report.endpoints) == 1
    return report.endpoints[0]


# ---------------------------------------------------------------------------
# Verdicts and measured evidence
# ---------------------------------------------------------------------------


def test_improved_fix_shows_structural_timing_and_redundant_work_evidence():
    before = _capture([6, 6, 6], varying=True, query_duration=1.0)
    after = _capture(
        [2, 2, 2], varying=False, query_duration=1.0, durations=[50.0, 51.0, 49.0]
    )
    report = compare_captures(before, after, before_label="before", after_label="after")

    assert report.id.startswith("rtcmp_")
    assert report.before_capture_id == "rtc_cmp_1"
    assert report.after_capture_id == "rtc_cmp_1"
    assert report.before_label == "before" and report.after_label == "after"
    assert report.service_before == report.service_after == "app"
    assert report.environment_before == report.environment_after == "local"
    assert report.min_requests == 3
    assert report.latency_threshold_pct == 20.0
    assert report.verdict == "improved"
    assert report.summary == "Overall: improved (1 improved endpoint(s))."
    assert report.warnings == []
    assert any("descriptive and not a statistical significance test" in line for line in report.notes)

    item = _endpoint(report)
    assert item.operation == "GET /api/orders/{id}"
    assert item.endpoint == "/api/orders/{id}"
    assert item.method == "GET"
    assert item.mapping_source == "observed"
    assert item.before_requests == item.after_requests == 3
    assert item.before_queries_per_request == 6.0
    assert item.after_queries_per_request == 2.0
    assert item.queries_per_request_delta_pct == -66.67
    assert item.before_db_time_per_request_ms == 6.0
    assert item.after_db_time_per_request_ms == 2.0
    assert item.db_time_delta_pct == -66.67
    assert item.before_latency_median_ms == 100.0
    assert item.after_latency_median_ms == 50.0
    assert item.latency_delta_pct == -50.0
    assert item.before_latency_p95_ms == 100.0
    assert item.after_latency_p95_ms == 50.9
    assert item.latency_p95_delta_pct == -49.1
    assert item.nplusone_before == 3
    assert item.nplusone_after == 0
    assert item.redundant_db_time_before_ms == 15.0
    assert item.redundant_db_time_after_ms == 0.0
    assert item.verdict == "improved"
    assert item.warnings == []

    evidence = "\n".join(item.evidence)
    assert "queries/request 6.00 -> 2.00 (-66.7%) [material]" in evidence
    assert "DB time/request 6.000 -> 2.000 ms (-66.7%)" in evidence
    assert "request latency median 100.000 ms -> 50.000 ms (-50.0%)" in evidence
    assert "request latency p95 100.000 ms -> 50.900 ms (-49.1%)" in evidence
    assert "N+1 occurrences 3 -> 0" in evidence
    assert "redundant DB time 15.000 -> 0.000 ms" in evidence


def test_regression_is_reported_with_after_n_plus_one_warning():
    before = _capture([2, 2, 2], durations=[50.0, 51.0, 49.0])
    after = _capture([6, 6, 6], varying=True, query_duration=1.0)
    report = compare_captures(before, after)

    assert report.verdict == "regressed"
    assert report.summary == "Overall: regressed (1 regressed endpoint(s))."
    item = _endpoint(report)
    assert item.verdict == "regressed"
    assert item.queries_per_request_delta_pct == 200.0
    assert item.db_time_delta_pct == 200.0
    assert item.latency_delta_pct == 100.0
    assert item.nplusone_before == 0
    assert item.nplusone_after == 3
    assert item.redundant_db_time_before_ms == 0.0
    assert item.redundant_db_time_after_ms == 15.0
    assert item.warnings == [
        "3 N+1 occurrence(s) still observed after the change."
    ]
    evidence = "\n".join(item.evidence)
    assert "queries/request 2.00 -> 6.00 (+200.0%) [material]" in evidence
    assert "N+1 occurrences 0 -> 3" in evidence
    assert "redundant DB time" not in evidence


def test_mixed_endpoint_improves_queries_and_db_time_but_regresses_latency():
    before = _capture([6, 6, 6], varying=True, durations=[50.0, 50.0, 50.0])
    after = _capture([2, 2, 2], durations=[100.0, 100.0, 100.0])
    report = compare_captures(before, after)

    assert report.verdict == "mixed"
    assert report.summary == "Overall: mixed (1 mixed endpoint(s))."
    item = _endpoint(report)
    assert item.verdict == "mixed"
    assert item.nplusone_before == 3 and item.nplusone_after == 0
    assert item.warnings == []
    evidence = "\n".join(item.evidence)
    assert "queries/request 6.00 -> 2.00" in evidence
    assert "DB time/request 6.000 -> 2.000 ms" in evidence
    assert "request latency median 50.000 ms -> 100.000 ms (+100.0%)" in evidence
    assert "request latency p95 50.000 ms -> 100.000 ms (+100.0%)" in evidence


def test_identical_behaviour_meeting_sample_requirements_is_unchanged():
    before = _capture([3, 3, 3], durations=[100.0] * 3, query_duration=2.0)
    after = _capture([3, 3, 3], durations=[100.0] * 3, query_duration=2.0)
    report = compare_captures(before, after)

    assert report.verdict == "unchanged"
    assert report.summary == "Overall: unchanged (1 unchanged endpoint(s))."
    item = _endpoint(report)
    assert item.verdict == "unchanged"
    assert item.queries_per_request_delta_pct == 0.0
    assert item.db_time_delta_pct == 0.0
    assert item.latency_delta_pct == 0.0
    assert item.nplusone_before == item.nplusone_after == 0
    assert item.warnings == []
    assert "queries/request 3.00 -> 3.00 (+0.0%) [within materiality threshold]" in item.evidence
    assert "DB time/request 6.000 -> 6.000 ms (+0.0%)" in item.evidence


def test_overall_mixed_when_one_endpoint_improves_and_another_regresses():
    before = _capture([6, 6, 6], varying=True, endpoint="/api/good")
    before.requests.extend(
        _capture(
            [2, 2, 2],
            endpoint="/api/bad",
            durations=[50.0] * 3,
            start_index=10,
        ).requests
    )
    after = _capture([2, 2, 2], endpoint="/api/good")
    after.requests.extend(
        _capture(
            [6, 6, 6],
            varying=True,
            endpoint="/api/bad",
            durations=[100.0] * 3,
            start_index=10,
        ).requests
    )
    report = compare_captures(before, after)

    assert [item.operation for item in report.endpoints] == [
        "GET /api/bad",
        "GET /api/good",
    ]
    verdicts = {item.operation: item.verdict for item in report.endpoints}
    assert verdicts == {"GET /api/bad": "regressed", "GET /api/good": "improved"}
    assert report.verdict == "mixed"
    assert report.summary == "Overall: mixed (1 improved, 1 regressed endpoint(s))."
    assert report.warnings == []


# ---------------------------------------------------------------------------
# Materiality rules and thresholds
# ---------------------------------------------------------------------------


def test_query_materiality_requires_both_absolute_delta_and_percent_delta():
    # +0.6 queries/request is >= 0.5 absolute but only +8.6%, below 10%.
    before = _capture([7] * 10)
    after = _capture([8] * 6 + [7] * 4)
    report = compare_captures(before, after)
    item = _endpoint(report)
    assert item.before_queries_per_request == 7.0
    assert item.after_queries_per_request == 7.6
    assert item.queries_per_request_delta_pct == 8.57
    assert item.verdict == "unchanged"
    assert "[within materiality threshold]" in item.evidence[0]

    # +0.3 queries/request is +15% but below 0.5 absolute.
    before = _capture([2] * 10)
    after = _capture([3] * 3 + [2] * 7)
    report = compare_captures(before, after)
    item = _endpoint(report)
    assert item.before_queries_per_request == 2.0
    assert item.after_queries_per_request == 2.3
    assert item.queries_per_request_delta_pct == 15.0
    assert item.verdict == "unchanged"
    assert "[within materiality threshold]" in item.evidence[0]


def test_db_time_threshold_is_inclusive_at_twenty_percent_and_configurable():
    before = _capture([3, 3, 3], query_duration=1.0)
    after = _capture([3, 3, 3], query_duration=1.2)
    report = compare_captures(before, after)
    assert report.verdict == "regressed"
    item = _endpoint(report)
    assert item.db_time_delta_pct == 20.0
    assert item.verdict == "regressed"
    assert "DB time/request 3.000 -> 3.600 ms (+20.0%)" in item.evidence[1]

    relaxed = compare_captures(before, after, latency_threshold_pct=25.0)
    assert _endpoint(relaxed).verdict == "unchanged"
    assert relaxed.verdict == "unchanged"


def test_latency_median_and_p95_threshold_and_override():
    before = _capture([3, 3, 3], durations=[100.0] * 3)
    after = _capture([3, 3, 3], durations=[120.0] * 3)
    report = compare_captures(before, after)
    item = _endpoint(report)
    assert item.verdict == "regressed"
    assert item.before_latency_median_ms == 100.0
    assert item.after_latency_median_ms == 120.0
    assert item.latency_delta_pct == 20.0
    assert item.latency_p95_delta_pct == 20.0
    evidence = "\n".join(item.evidence)
    assert "request latency median 100.000 ms -> 120.000 ms (+20.0%)" in evidence
    assert "request latency p95 100.000 ms -> 120.000 ms (+20.0%)" in evidence

    below = compare_captures(before, _capture([3, 3, 3], durations=[119.0] * 3))
    assert _endpoint(below).verdict == "unchanged"

    relaxed = compare_captures(before, after, latency_threshold_pct=50.0)
    assert _endpoint(relaxed).verdict == "unchanged"


def test_zero_baseline_is_material_for_structural_and_timing_signals():
    # An endpoint that previously did zero queries per request cannot divide by
    # zero for a percentage; any positive observed work is material.
    before_req = _request(1, 0, duration=0.0)
    after_req = _request(2, 1, varying=True, duration=10.0, query_duration=2.0)
    before = RuntimeCapture(
        id="rtc_zero_before",
        metadata=RuntimeCaptureMetadata(),
        requests=[before_req],
    )
    after = RuntimeCapture(
        id="rtc_zero_after",
        metadata=RuntimeCaptureMetadata(),
        requests=[after_req],
    )
    report = compare_captures(before, after, min_requests=1, latency_threshold_pct=20.0)
    item = _endpoint(report)
    assert item.before_queries_per_request == 0.0
    assert item.after_queries_per_request == 1.0
    assert item.queries_per_request_delta_pct is None
    assert item.before_db_time_per_request_ms == 0.0
    assert item.after_db_time_per_request_ms == 2.0
    assert item.before_latency_median_ms == 0.0
    assert item.after_latency_median_ms == 10.0
    assert item.verdict == "regressed"
    evidence = "\n".join(item.evidence)
    assert "[material]" in item.evidence[0]
    assert "delta" not in evidence  # no synthetic percentage shown for zero baseline


# ---------------------------------------------------------------------------
# Sample sufficiency and missing evidence
# ---------------------------------------------------------------------------


def test_insufficient_requests_make_timing_inconclusive_and_warn():
    before = _capture([6, 6], varying=True)
    after = _capture([2, 2])
    report = compare_captures(before, after)
    item = _endpoint(report)
    assert item.verdict == "improved"
    assert item.warnings == [
        "Insufficient requests for timing comparison: before=2, after=2, need >= 3 on both sides."
    ]
    evidence = "\n".join(item.evidence)
    assert "DB time/request 6.000 -> 2.000 ms" in evidence
    assert "DB time/request 6.000 -> 2.000 ms (-66.7%) [insufficient requests]" in evidence
    assert "[insufficient requests]" in item.evidence[1]
    assert "[insufficient samples]" in item.evidence[2]
    assert "[insufficient samples]" in item.evidence[3]

    # Lowering min_requests permits timing comparison with the same captures.
    relaxed = compare_captures(before, after, min_requests=2)
    relaxed_item = _endpoint(relaxed)
    assert relaxed_item.verdict == "improved"
    assert relaxed_item.warnings == []


def test_sufficient_requests_without_observed_durations_are_inconclusive():
    before = _capture([3, 3, 3], durations=[None, None, None])
    after = _capture([3, 3, 3], durations=[None, None, None])
    report = compare_captures(before, after)

    assert report.verdict == "inconclusive"
    assert report.summary == "Overall: inconclusive (1 inconclusive endpoint(s))."
    item = _endpoint(report)
    assert item.verdict == "inconclusive"
    assert item.before_latency_median_ms is None
    assert item.after_latency_median_ms is None
    assert item.latency_delta_pct is None
    assert item.warnings == [
        "Request latency comparison inconclusive: need >= 3 observed request durations "
        "on both sides (before: 0/3, after: 0/3)."
    ]
    assert "[insufficient samples]" in item.evidence[2]
    assert "[insufficient samples]" in item.evidence[3]


# ---------------------------------------------------------------------------
# Endpoint sets and unattributed operations
# ---------------------------------------------------------------------------


def test_operations_present_on_only_one_side_are_not_comparable():
    before = _capture([3, 3, 3], endpoint="/api/before")
    after = _capture([3, 3, 3], endpoint="/api/after")
    report = compare_captures(before, after)

    assert report.verdict == "inconclusive"
    assert report.summary == "Overall: inconclusive (2 not_comparable endpoint(s))."
    by_op = {item.operation: item for item in report.endpoints}
    assert by_op["GET /api/before"].verdict == "not_comparable"
    assert by_op["GET /api/before"].before_requests == 3
    assert by_op["GET /api/before"].after_requests == 0
    assert by_op["GET /api/before"].before_queries_per_request == 3.0
    assert by_op["GET /api/before"].after_queries_per_request is None
    assert by_op["GET /api/before"].nplusone_before == 0
    assert by_op["GET /api/before"].evidence == []
    assert by_op["GET /api/before"].warnings == [
        "Operation only present in the before capture (missing from after); not comparable."
    ]
    assert by_op["GET /api/after"].verdict == "not_comparable"
    assert by_op["GET /api/after"].before_requests == 0
    assert by_op["GET /api/after"].after_requests == 3
    assert by_op["GET /api/after"].before_queries_per_request is None
    assert by_op["GET /api/after"].after_queries_per_request == 3.0
    assert by_op["GET /api/after"].after_db_time_per_request_ms == 3.0
    assert by_op["GET /api/after"].warnings == [
        "Operation only present in the after capture (missing from before); not comparable."
    ]


def test_unattributed_endpoint_is_compared_and_keeps_unattributed_provenance():
    before = _capture([3, 3, 3])
    after = _capture([3, 3, 3])
    for capture in (before, after):
        for request in capture.requests:
            request.endpoint = None
            request.method = None
            request.endpoint_source = "unattributed"
            request.mapping_source = "unattributed"
    report = compare_captures(before, after)
    item = _endpoint(report)
    assert item.operation == "(unattributed)"
    assert item.endpoint is None
    assert item.method is None
    assert item.mapping_source == "unattributed"
    assert item.verdict == "unchanged"


def test_empty_captures_are_inconclusive_with_no_endpoints():
    before = RuntimeCapture(id="rtc_empty_before", metadata=RuntimeCaptureMetadata())
    after = RuntimeCapture(id="rtc_empty_after", metadata=RuntimeCaptureMetadata())
    report = compare_captures(before, after)

    assert report.verdict == "inconclusive"
    assert report.endpoints == []
    assert report.summary == "Overall: inconclusive (no endpoints observed)."
    assert report.notes == [
        "Comparison is over observed runtime samples at the endpoint level. Structural evidence "
        "(queries/request and N+1 classification) is deterministic for the recorded events; "
        "timing deltas are descriptive and not a statistical significance test."
    ]
    assert report.warnings == []


# ---------------------------------------------------------------------------
# Capture context warnings and validation
# ---------------------------------------------------------------------------


def test_context_mismatches_and_truncation_produce_explicit_warnings():
    before = _capture(
        [3, 3, 3],
        service="svc-a",
        environment="staging",
        python_version="3.11.0",
        platform="linux",
        sample_rate=1.0,
        sampled=False,
        truncated=False,
        git_commit="aaa111",
    )
    after = _capture(
        [3, 3, 3],
        service="svc-b",
        environment="prod",
        python_version="3.12.0",
        platform="win32",
        sample_rate=0.5,
        sampled=True,
        truncated=True,
        git_commit="bbb222",
    )
    report = compare_captures(before, after)

    assert report.verdict == "unchanged"
    assert report.git_commit_before == "aaa111"
    assert report.git_commit_after == "bbb222"
    assert report.warnings == [
        "Captures come from different services ('svc-a' vs 'svc-b'); comparison may not be meaningful.",
        "Captures were recorded in different environments ('staging' vs 'prod').",
        "Captures were recorded on different Python/platform versions "
        "(3.11.0/linux vs 3.12.0/win32).",
        "Sampling rates differ (before=1, after=0.5); observed counts are not directly comparable.",
        "One or both captures were truncated (dropped requests/events); results cover "
        "recorded observations only.",
    ]
    assert "Git commit before=aaa111, after=bbb222." in report.notes


def test_equal_sampling_rates_that_are_sampled_warn_about_observed_samples():
    before = _capture([3, 3, 3], sample_rate=0.5, sampled=True)
    after = _capture([3, 3, 3], sample_rate=0.5, sampled=False)
    report = compare_captures(before, after)
    assert report.warnings == [
        "Request sampling was active in one or both captures; counts are observed samples."
    ]


def test_invalid_comparison_options_raise_value_error():
    capture = _capture([3, 3, 3])
    with pytest.raises(ValueError, match="min_requests"):
        compare_captures(capture, capture, min_requests=0)
    with pytest.raises(ValueError, match="latency_threshold_pct"):
        compare_captures(capture, capture, latency_threshold_pct=-1)
    with pytest.raises(ValueError):
        compare_captures(capture, capture, min_repetitions=1)
    with pytest.raises(ValueError):
        compare_captures(capture, capture, min_distinct_bindings=1)
