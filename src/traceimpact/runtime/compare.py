"""Before/after comparison of runtime captures.

Comparison is endpoint-by-endpoint and evidence-based:

* Structural signals (observed queries/request and N+1 occurrence counts) are
  compared from observed counts.
* Timing signals (request latency median/p95 and DB time per request) are
  compared only when both sides meet the minimum request count and have
  observed request durations; otherwise they are marked inconclusive with an
  explicit warning.
* Material changes use ``thresholds.latency_pct`` for timing and DB time and
  a fixed materiality rule for queries/request (>= 0.5 queries/request AND
  >= 10%).
* No statistical significance claim is made for timing with small samples.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from traceimpact.models.runtime import (
    EndpointSummary,
    RuntimeCapture,
    RuntimeComparisonReport,
    RuntimeEndpointComparison,
)
from traceimpact.runtime.analyzer import analyze_capture

QUERIES_PER_REQUEST_MIN_ABSOLUTE_DELTA = 0.5
QUERIES_PER_REQUEST_MIN_PCT = 10.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _pct_delta(before: Optional[float], after: Optional[float]) -> Optional[float]:
    if before is None or after is None:
        return None
    if before == 0:
        return 0.0 if after == 0 else None
    return round((after - before) / abs(before) * 100.0, 2)


def _fmt(value: Optional[float], unit: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:.3f}{unit}"


def _compare_endpoint(
    before: EndpointSummary,
    after: EndpointSummary,
    *,
    min_requests: int,
    latency_threshold_pct: float,
) -> RuntimeEndpointComparison:
    operation = after.operation or before.operation
    mapping_source = (
        "observed"
        if before.mapping_source == "observed" or after.mapping_source == "observed"
        else "unattributed"
    )
    evidence: list[str] = []
    warnings: list[str] = []
    improvements: list[str] = []
    regressions: list[str] = []

    qpr_before = before.queries_per_request
    qpr_after = after.queries_per_request
    qpr_pct = _pct_delta(qpr_before, qpr_after)

    db_before = before.db_time_per_request_ms
    db_after = after.db_time_per_request_ms
    db_pct = _pct_delta(db_before, db_after)

    med_before = before.request_latency_median_ms
    med_after = after.request_latency_median_ms
    med_pct = _pct_delta(med_before, med_after)

    p95_before = before.request_latency_p95_ms
    p95_after = after.request_latency_p95_ms
    p95_pct = _pct_delta(p95_before, p95_after)

    sample_sufficient = before.request_count >= min_requests and after.request_count >= min_requests
    latency_sufficient = (
        sample_sufficient
        and before.duration_observed_count >= min_requests
        and after.duration_observed_count >= min_requests
        and med_before is not None
        and med_after is not None
        and p95_before is not None
        and p95_after is not None
    )

    # Structural signal: queries per request.
    qpr_abs_delta = after.queries_per_request - before.queries_per_request
    qpr_material = (
        abs(qpr_abs_delta) >= QUERIES_PER_REQUEST_MIN_ABSOLUTE_DELTA
        and (
            (qpr_pct is not None and abs(qpr_pct) >= QUERIES_PER_REQUEST_MIN_PCT)
            or (qpr_before == 0 and qpr_after > 0)
        )
    )
    if qpr_material:
        message = (
            f"queries/request {qpr_before:.2f} -> {qpr_after:.2f} "
            f"(delta {qpr_abs_delta:+.2f}"
            + (f", {qpr_pct:+.1f}%" if qpr_pct is not None else "")
            + ")"
        )
        if qpr_after < qpr_before:
            improvements.append(message)
        else:
            regressions.append(message)

    # Structural signal: N+1 occurrences.
    if after.nplusone_occurrences < before.nplusone_occurrences:
        improvements.append(
            f"N+1 occurrences {before.nplusone_occurrences} -> {after.nplusone_occurrences}"
        )
    elif after.nplusone_occurrences > before.nplusone_occurrences:
        regressions.append(
            f"N+1 occurrences {before.nplusone_occurrences} -> {after.nplusone_occurrences}"
        )

    # Timing: DB time per request (requires minimum request counts only).
    if sample_sufficient:
        if db_before == 0:
            db_material = db_after > 0
        else:
            db_material = db_pct is not None and abs(db_pct) >= latency_threshold_pct
        if db_material:
            message = (
                f"DB time/request {db_before:.3f} -> {db_after:.3f} ms"
                + (f" ({db_pct:+.1f}%)" if db_pct is not None else "")
            )
            if db_after < db_before:
                improvements.append(message)
            else:
                regressions.append(message)
    else:
        warnings.append(
            f"Insufficient requests for timing comparison: before={before.request_count}, "
            f"after={after.request_count}, need >= {min_requests} on both sides."
        )

    # Timing: request latency median and p95 (requires observed durations).
    if latency_sufficient:
        for label, bval, aval, pct in (
            ("request latency median", med_before, med_after, med_pct),
            ("request latency p95", p95_before, p95_after, p95_pct),
        ):
            if bval is None or aval is None:
                continue
            if bval == 0:
                material = aval > 0
            else:
                material = pct is not None and abs(pct) >= latency_threshold_pct
            if material:
                message = (
                    f"{label} {bval:.2f} -> {aval:.2f} ms"
                    + (f" ({pct:+.1f}%)" if pct is not None else "")
                )
                if aval < bval:
                    improvements.append(message)
                else:
                    regressions.append(message)
    elif sample_sufficient:
        warnings.append(
            "Request latency comparison inconclusive: need >= "
            f"{min_requests} observed request durations on both sides "
            f"(before: {before.duration_observed_count}/{before.request_count}, "
            f"after: {after.duration_observed_count}/{after.request_count})."
        )

    if after.nplusone_occurrences > 0:
        warnings.append(
            f"{after.nplusone_occurrences} N+1 occurrence(s) still observed after the change."
        )

    # Evidence records the measured values regardless of materiality.
    evidence.append(
        f"queries/request {qpr_before:.2f} -> {qpr_after:.2f}"
        + (f" ({qpr_pct:+.1f}%)" if qpr_pct is not None else "")
        + (" [material]" if qpr_material else " [within materiality threshold]")
    )
    evidence.append(
        f"DB time/request {db_before:.3f} -> {db_after:.3f} ms"
        + (f" ({db_pct:+.1f}%)" if db_pct is not None else "")
        + ("" if sample_sufficient else " [insufficient requests]")
    )
    evidence.append(
        f"request latency median {_fmt(med_before, ' ms')} -> {_fmt(med_after, ' ms')}"
        + (f" ({med_pct:+.1f}%)" if med_pct is not None else "")
        + ("" if latency_sufficient else " [insufficient samples]")
    )
    evidence.append(
        f"request latency p95 {_fmt(p95_before, ' ms')} -> {_fmt(p95_after, ' ms')}"
        + (f" ({p95_pct:+.1f}%)" if p95_pct is not None else "")
        + ("" if latency_sufficient else " [insufficient samples]")
    )
    evidence.append(
        f"N+1 occurrences {before.nplusone_occurrences} -> {after.nplusone_occurrences}"
    )
    if after.nplusone_occurrences < before.nplusone_occurrences:
        evidence.append(
            f"redundant DB time {before.redundant_db_time_ms:.3f} -> "
            f"{after.redundant_db_time_ms:.3f} ms"
        )

    if improvements and regressions:
        verdict = "mixed"
    elif regressions:
        verdict = "regressed"
    elif improvements:
        verdict = "improved"
    elif sample_sufficient and latency_sufficient:
        verdict = "unchanged"
    else:
        verdict = "inconclusive"

    return RuntimeEndpointComparison(
        operation=operation,
        endpoint=after.endpoint or before.endpoint,
        method=after.method or before.method,
        mapping_source=mapping_source,
        before_requests=before.request_count,
        after_requests=after.request_count,
        before_queries_per_request=qpr_before,
        after_queries_per_request=qpr_after,
        queries_per_request_delta_pct=qpr_pct,
        before_db_time_per_request_ms=db_before,
        after_db_time_per_request_ms=db_after,
        db_time_delta_pct=db_pct,
        before_latency_median_ms=med_before,
        after_latency_median_ms=med_after,
        latency_delta_pct=med_pct,
        before_latency_p95_ms=p95_before,
        after_latency_p95_ms=p95_after,
        latency_p95_delta_pct=p95_pct,
        nplusone_before=before.nplusone_occurrences,
        nplusone_after=after.nplusone_occurrences,
        redundant_db_time_before_ms=before.redundant_db_time_ms,
        redundant_db_time_after_ms=after.redundant_db_time_ms,
        verdict=verdict,
        evidence=evidence,
        warnings=warnings,
    )


def _not_comparable(
    operation: str, present: Optional[EndpointSummary], side: str
) -> RuntimeEndpointComparison:
    missing = "after" if side == "before" else "before"
    if present is None:
        return RuntimeEndpointComparison(
            operation=operation,
            verdict="not_comparable",
            warnings=[f"Operation only present in the {side} capture (missing from {missing})."],
        )
    return RuntimeEndpointComparison(
        operation=operation,
        endpoint=present.endpoint,
        method=present.method,
        mapping_source=present.mapping_source,
        before_requests=present.request_count if side == "before" else 0,
        after_requests=present.request_count if side == "after" else 0,
        before_queries_per_request=present.queries_per_request if side == "before" else None,
        after_queries_per_request=present.queries_per_request if side == "after" else None,
        before_latency_median_ms=present.request_latency_median_ms if side == "before" else None,
        after_latency_median_ms=present.request_latency_median_ms if side == "after" else None,
        before_latency_p95_ms=present.request_latency_p95_ms if side == "before" else None,
        after_latency_p95_ms=present.request_latency_p95_ms if side == "after" else None,
        before_db_time_per_request_ms=present.db_time_per_request_ms if side == "before" else None,
        after_db_time_per_request_ms=present.db_time_per_request_ms if side == "after" else None,
        nplusone_before=present.nplusone_occurrences if side == "before" else 0,
        nplusone_after=present.nplusone_occurrences if side == "after" else 0,
        redundant_db_time_before_ms=present.redundant_db_time_ms if side == "before" else 0.0,
        redundant_db_time_after_ms=present.redundant_db_time_ms if side == "after" else 0.0,
        verdict="not_comparable",
        warnings=[
            f"Operation only present in the {side} capture (missing from {missing}); "
            "not comparable."
        ],
    )


def compare_captures(
    before: RuntimeCapture,
    after: RuntimeCapture,
    *,
    min_requests: Optional[int] = None,
    latency_threshold_pct: Optional[float] = None,
    min_repetitions: Optional[int] = None,
    min_distinct_bindings: Optional[int] = None,
    before_label: Optional[str] = None,
    after_label: Optional[str] = None,
) -> RuntimeComparisonReport:
    """Compare a before capture with an after capture.

    Defaults: ``min_requests=3`` and ``latency_threshold_pct=20``.
    """
    min_req = 3 if min_requests is None else int(min_requests)
    if min_req < 1:
        raise ValueError("min_requests must be >= 1")
    threshold = 20.0 if latency_threshold_pct is None else float(latency_threshold_pct)
    if threshold < 0:
        raise ValueError("latency_threshold_pct must be >= 0")

    before_analysis = analyze_capture(
        before, min_repetitions=min_repetitions, min_distinct_bindings=min_distinct_bindings
    )
    after_analysis = analyze_capture(
        after, min_repetitions=min_repetitions, min_distinct_bindings=min_distinct_bindings
    )
    before_map = {e.operation: e for e in before_analysis.endpoints}
    after_map = {e.operation: e for e in after_analysis.endpoints}

    comparisons: list[RuntimeEndpointComparison] = []
    for operation in sorted(set(before_map) | set(after_map)):
        b_ep = before_map.get(operation)
        a_ep = after_map.get(operation)
        if b_ep is None or a_ep is None:
            comparisons.append(
                _not_comparable(operation, b_ep or a_ep, "before" if b_ep is not None else "after")
            )
            continue
        comparisons.append(
            _compare_endpoint(
                b_ep,
                a_ep,
                min_requests=min_req,
                latency_threshold_pct=threshold,
            )
        )

    warnings: list[str] = []
    if before.metadata.service != after.metadata.service:
        warnings.append(
            f"Captures come from different services ({before.metadata.service!r} vs "
            f"{after.metadata.service!r}); comparison may not be meaningful."
        )
    if before.metadata.environment != after.metadata.environment:
        warnings.append(
            f"Captures were recorded in different environments ({before.metadata.environment!r} vs "
            f"{after.metadata.environment!r})."
        )
    if (
        before.metadata.python_version != after.metadata.python_version
        or before.metadata.platform != after.metadata.platform
    ):
        warnings.append(
            "Captures were recorded on different Python/platform versions "
            f"({before.metadata.python_version}/{before.metadata.platform} vs "
            f"{after.metadata.python_version}/{after.metadata.platform})."
        )
    if before.metadata.sample_rate != after.metadata.sample_rate:
        warnings.append(
            f"Sampling rates differ (before={before.metadata.sample_rate:g}, "
            f"after={after.metadata.sample_rate:g}); observed counts are not directly comparable."
        )
    elif before.metadata.sampled or after.metadata.sampled:
        warnings.append(
            "Request sampling was active in one or both captures; counts are observed samples."
        )
    if before.metadata.truncated or after.metadata.truncated:
        warnings.append(
            "One or both captures were truncated (dropped requests/events); results cover "
            "recorded observations only."
        )

    comparable = [c for c in comparisons if c.verdict != "not_comparable"]
    verdicts = [c.verdict for c in comparable]
    has_improve = any(v in {"improved", "mixed"} for v in verdicts)
    has_regress = any(v in {"regressed", "mixed"} for v in verdicts)
    if not comparable:
        overall = "inconclusive"
    elif has_improve and has_regress:
        overall = "mixed"
    elif has_regress:
        overall = "regressed"
    elif has_improve:
        overall = "improved"
    elif any(v == "inconclusive" for v in verdicts):
        overall = "inconclusive"
    elif any(v == "unchanged" for v in verdicts):
        overall = "unchanged"
    else:
        overall = "inconclusive"

    counts = {name: sum(1 for c in comparisons if c.verdict == name) for name in (
        "improved", "regressed", "mixed", "unchanged", "inconclusive", "not_comparable"
    )}
    summary = (
        f"Overall: {overall} ("
        + ", ".join(f"{count} {name}" for name, count in counts.items() if count)
        + (" endpoint(s)" if any(counts.values()) else "no endpoints observed")
        + ")."
    )
    notes = [
        "Comparison is over observed runtime samples at the endpoint level. Structural evidence "
        "(queries/request and N+1 classification) is deterministic for the recorded events; "
        "timing deltas are descriptive and not a statistical significance test.",
    ]
    if before.metadata.git_commit or after.metadata.git_commit:
        notes.append(
            f"Git commit before={before.metadata.git_commit or 'unknown'}, "
            f"after={after.metadata.git_commit or 'unknown'}."
        )

    return RuntimeComparisonReport(
        id="rtcmp_" + uuid.uuid4().hex[:12],
        created_at=_utcnow(),
        before_capture_id=before.id,
        after_capture_id=after.id,
        before_label=before_label,
        after_label=after_label,
        service_before=before.metadata.service,
        service_after=after.metadata.service,
        environment_before=before.metadata.environment,
        environment_after=after.metadata.environment,
        git_commit_before=before.metadata.git_commit,
        git_commit_after=after.metadata.git_commit,
        min_requests=min_req,
        latency_threshold_pct=threshold,
        verdict=overall,
        summary=summary,
        endpoints=comparisons,
        warnings=warnings,
        notes=notes,
    )


__all__ = [
    "QUERIES_PER_REQUEST_MIN_ABSOLUTE_DELTA",
    "QUERIES_PER_REQUEST_MIN_PCT",
    "compare_captures",
]
