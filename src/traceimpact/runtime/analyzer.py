"""Deterministic analysis of runtime captures.

Given a :class:`RuntimeCapture` this module produces:

* per-endpoint summaries with request-latency and database-time correlation;
* per-query shape summaries and observed query->endpoint usage;
* per-request correlation summaries;
* evidence-graded repeated-pattern classifications, with N+1 candidates
  quantified in redundant executions and estimated redundant DB time.

Classification is intentionally conservative and explainable. Only patterns
classified ``n_plus_one`` (medium/high confidence) appear in
``RuntimeAnalysis.nplusone_findings``; legitimate repeated/constant queries,
batched statements, below-threshold repeats and weakly-varying repeats remain
visible in ``repeated_patterns`` with their classification and reason.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from traceimpact.analysis.statistics import mean, median, percentile
from traceimpact.models.runtime import (
    EndpointSummary,
    QueryEndpointUsage,
    QueryEvent,
    QuerySummary,
    RepeatedPattern,
    RuntimeAnalysis,
    RuntimeCapture,
    RuntimeRequest,
    RuntimeRequestSummary,
    operation_label,
)

DEFAULT_MIN_REPETITIONS = 5
DEFAULT_MIN_DISTINCT_BINDINGS = 2
MINIMUM_VARIATION_RATIO = 0.5
HIGH_CONFIDENCE_VARIATION_RATIO = 0.8

_CLASS_PRIORITY = {
    "n_plus_one": 0,
    "inconclusive_repeat": 1,
    "repeated_constant": 2,
    "batched": 3,
    "below_threshold": 4,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _r(value: float, digits: int = 3) -> float:
    return round(float(value), digits)


def _source_label(event: QueryEvent) -> Optional[str]:
    if event.source is None:
        return None
    if event.source.line is not None:
        return f"{event.source.file}:{event.source.line}"
    return event.source.file


def _dominant(values: list[str], default: str = "other") -> str:
    cleaned = [v for v in values if v]
    if not cleaned:
        return default
    counts = Counter(cleaned)
    best_count = max(counts.values())
    for value in cleaned:
        if counts[value] == best_count:
            return value
    return default


@dataclass
class _PatternAcc:
    shape_key: str
    sql: str = ""
    fingerprint: str = ""
    statement_types: list[str] = field(default_factory=list)
    occurrences: int = 0
    total_executions: int = 0
    max_executions_per_request: int = 0
    binding_keys: set[str] = field(default_factory=set)
    max_distinct_bindings_per_request: int = 0
    total_db_time_ms: float = 0.0
    durations_ms: list[float] = field(default_factory=list)
    redundant_executions: int = 0
    redundant_db_time_ms: float = 0.0
    max_n_plus_one_ratio: float = 0.0
    endpoints: set[str] = field(default_factory=set)
    sources: set[str] = field(default_factory=set)
    occurrence_classes: list[str] = field(default_factory=list)
    high_confidence: bool = False
    medium_confidence: bool = False
    medium_confidence_notes: list[str] = field(default_factory=list)
    inconclusive_detail: str = ""
    evidence: list[str] = field(default_factory=list)


def _classify_occurrence(
    events: list[QueryEvent],
    *,
    request: RuntimeRequest,
    operation: str,
    min_repetitions: int,
    min_distinct_bindings: int,
) -> tuple[str, str, int, float, int, float, str]:
    """Classify one query shape repeated within one request.

    Returns (classification, confidence, executions, distinct_bindings,
    redundant_executions, redundant_db_time_ms, occurrence_reason).
    """
    count = len(events)
    bindings = {event.binding_key for event in events if event.binding_key}
    distinct = len(bindings)
    variation_ratio = (distinct / count) if count else 0.0
    durations = [max(0.0, float(event.duration_ms or 0.0)) for event in events]
    total_time = sum(durations)
    clean = all(event.status == "ok" for event in events)
    batched = any(event.executemany for event in events)
    statement_type = _dominant([event.statement_type for event in events])
    sources_here = {_source_label(event) for event in events if _source_label(event)}
    consistent_source = len(sources_here) <= 1

    redundant_exec = max(0, count - 1)
    redundant_time = max(0.0, total_time - median(durations)) if durations else 0.0

    if batched:
        return (
            "batched",
            "low",
            count,
            distinct,
            redundant_exec,
            redundant_time,
            "executed with executemany/batch markers",
        )
    if count < min_repetitions:
        return (
            "below_threshold",
            "low",
            count,
            distinct,
            redundant_exec,
            redundant_time,
            f"executed {count}x in one request, below min_repetitions={min_repetitions}",
        )
    if distinct <= 1:
        return (
            "repeated_constant",
            "low",
            count,
            distinct,
            redundant_exec,
            redundant_time,
            f"executed {count}x in one request with identical bindings (constant/repeated access, not parameter variation)",
        )
    if distinct < min_distinct_bindings:
        return (
            "inconclusive_repeat",
            "low",
            count,
            distinct,
            redundant_exec,
            redundant_time,
            f"only {distinct} distinct binding(s), below min_distinct_bindings={min_distinct_bindings}",
        )
    if variation_ratio < MINIMUM_VARIATION_RATIO:
        return (
            "inconclusive_repeat",
            "low",
            count,
            distinct,
            redundant_exec,
            redundant_time,
            f"variation ratio {variation_ratio:.0%} below {MINIMUM_VARIATION_RATIO:.0%} (mostly identical repeats)",
        )
    high = (
        variation_ratio >= HIGH_CONFIDENCE_VARIATION_RATIO
        and statement_type == "select"
        and clean
        and consistent_source
    )
    confidence = "high" if high else "medium"
    reason = (
        f"{count} executions in one request with {distinct} distinct bindings "
        f"(variation {variation_ratio:.0%}, {statement_type}"
        f"{'' if clean else ', contains errors'}"
        f"{'' if consistent_source else ', multiple source locations'})"
    )
    return "n_plus_one", confidence, count, distinct, redundant_exec, redundant_time, reason


def _pattern_from_acc(
    acc: _PatternAcc,
    total_capture_db_time_ms: float,
    *,
    min_repetitions: int,
) -> RepeatedPattern:
    classes = acc.occurrence_classes
    if "n_plus_one" in classes:
        classification = "n_plus_one"
    elif "inconclusive_repeat" in classes:
        classification = "inconclusive_repeat"
    elif "repeated_constant" in classes:
        classification = "repeated_constant"
    elif "batched" in classes:
        classification = "batched"
    else:
        classification = "below_threshold"

    if classification == "n_plus_one":
        confidence = "high" if acc.high_confidence else "medium"
    else:
        confidence = "low"

    statement_type = _dominant(acc.statement_types)
    share = (acc.redundant_db_time_ms / total_capture_db_time_ms) if total_capture_db_time_ms > 0 else 0.0
    max_exec = acc.max_executions_per_request

    if classification == "n_plus_one":
        reason = (
            f"Query shape executed up to {max_exec}x in a single request "
            f"with up to {acc.max_distinct_bindings_per_request} distinct bindings "
            f"(max variation {acc.max_n_plus_one_ratio:.0%}); repeated parameter-varying "
            f"{statement_type} pattern consistent with N+1 access."
        )
        if acc.medium_confidence_notes:
            details = "; ".join(acc.medium_confidence_notes)
            if acc.high_confidence:
                reason += f" Some requests had lower-confidence evidence: {details}."
            else:
                reason += f" Confidence medium: {details}."
        explanation = (
            f"{acc.redundant_executions} redundant execution(s) across {acc.occurrences} "
            f"request(s); estimated {acc.redundant_db_time_ms:.3f} ms redundant DB time "
            f"(one execution per request treated as inherent)."
        )
    elif classification == "repeated_constant":
        reason = (
            f"Same statement executed up to {max_exec}x in a request with identical "
            "bindings; treated as legitimate repeated/constant access, not N+1."
        )
        explanation = "Excluded from N+1 findings and redundant-time estimates."
    elif classification == "inconclusive_repeat":
        detail = acc.inconclusive_detail or "weak binding variation or too few distinct bindings"
        reason = (
            f"Repeated query shape (up to {max_exec}x per request) classified inconclusive: "
            f"{detail}; excluded from N+1 findings."
        )
        explanation = "Excluded from N+1 findings; review thresholds or the code path if unexpected."
    elif classification == "batched":
        reason = "Query shape was executed via executemany/batch markers; excluded from N+1 findings."
        explanation = "Batch execution is expected to perform repeated work inside one driver call."
    else:
        reason = (
            f"Query shape repeated up to {max_exec}x per request, below the N+1 repetition "
            f"threshold (min_repetitions={min_repetitions}); recorded for visibility only."
        )
        explanation = "Below-threshold repeats are recorded for visibility only."

    evidence = list(acc.evidence[:6])
    for source in sorted(acc.sources)[:4]:
        evidence.append(f"source: {source}")
    if acc.endpoints:
        evidence.append("observed endpoint(s): " + ", ".join(sorted(acc.endpoints)))
    evidence = evidence[:12]

    return RepeatedPattern(
        fingerprint=acc.fingerprint,
        shape_key=acc.shape_key,
        sql=acc.sql,
        statement_type=statement_type,
        classification=classification,
        confidence=confidence,
        occurrences=acc.occurrences,
        total_executions=acc.total_executions,
        max_executions_per_request=max_exec,
        distinct_bindings=len(acc.binding_keys),
        max_distinct_bindings_per_request=acc.max_distinct_bindings_per_request,
        total_db_time_ms=_r(acc.total_db_time_ms),
        median_db_time_ms=_r(median(acc.durations_ms)) if acc.durations_ms else 0.0,
        redundant_executions=acc.redundant_executions,
        redundant_db_time_ms=_r(acc.redundant_db_time_ms),
        share_of_db_time=_r(share, 4),
        endpoints=sorted(acc.endpoints),
        sources=sorted(acc.sources),
        reason=reason,
        evidence=evidence,
        explanation=explanation,
    )


def analyze_capture(
    capture: RuntimeCapture,
    *,
    min_repetitions: Optional[int] = None,
    min_distinct_bindings: Optional[int] = None,
) -> RuntimeAnalysis:
    """Analyze a runtime capture into endpoint/query/N+1 evidence.

    Thresholds default to 5 repetitions and 2 distinct bindings per request.
    Raises ``ValueError`` for invalid thresholds.
    """
    min_reps = DEFAULT_MIN_REPETITIONS if min_repetitions is None else int(min_repetitions)
    min_distinct = (
        DEFAULT_MIN_DISTINCT_BINDINGS if min_distinct_bindings is None else int(min_distinct_bindings)
    )
    if min_reps < 2:
        raise ValueError("min_repetitions must be >= 2")
    if min_distinct < 2:
        raise ValueError("min_distinct_bindings must be >= 2")

    metadata = capture.metadata
    requests = list(capture.requests)

    pattern_acc: dict[str, _PatternAcc] = {}
    endpoint_acc: dict[str, dict[str, Any]] = {}
    query_acc: dict[str, dict[str, Any]] = {}
    request_summaries: list[RuntimeRequestSummary] = []

    total_db_time = 0.0
    total_events = 0
    all_durations: list[float] = []

    for request in requests:
        operation = operation_label(request.method, request.endpoint)
        events = list(request.queries)
        request_db_time = 0.0
        shape_events: dict[str, list[QueryEvent]] = {}
        for event in events:
            duration = max(0.0, float(event.duration_ms or 0.0))
            request_db_time += duration
            total_events += 1
            key = event.shape_key or event.sql
            shape_events.setdefault(key, []).append(event)

        # --- request-level pattern classification -------------------------
        request_n_plus_one_count = 0
        request_redundant_time = 0.0
        request_redundant_exec = 0
        for shape_key, group in shape_events.items():
            if len(group) < 2:
                continue
            classification, confidence, count, distinct, redundant_exec, redundant_time, reason = (
                _classify_occurrence(
                    group,
                    request=request,
                    operation=operation,
                    min_repetitions=min_reps,
                    min_distinct_bindings=min_distinct,
                )
            )
            durations = [max(0.0, float(e.duration_ms or 0.0)) for e in group]
            sum_time = sum(durations)
            first = group[0]
            acc = pattern_acc.get(shape_key)
            if acc is None:
                acc = _PatternAcc(
                    shape_key=shape_key,
                    sql=first.sql,
                    fingerprint=first.fingerprint,
                )
                pattern_acc[shape_key] = acc
            if not acc.sql:
                acc.sql = first.sql
            if not acc.fingerprint:
                acc.fingerprint = first.fingerprint
            acc.statement_types.extend(e.statement_type for e in group)
            acc.occurrences += 1
            acc.total_executions += count
            acc.max_executions_per_request = max(acc.max_executions_per_request, count)
            acc.binding_keys.update(e.binding_key for e in group if e.binding_key)
            acc.max_distinct_bindings_per_request = max(
                acc.max_distinct_bindings_per_request, distinct
            )
            acc.total_db_time_ms += sum_time
            acc.durations_ms.extend(durations)
            acc.occurrence_classes.append(classification)
            if classification == "n_plus_one":
                acc.redundant_executions += redundant_exec
                acc.redundant_db_time_ms += redundant_time
                ratio = (distinct / count) if count else 0.0
                acc.max_n_plus_one_ratio = max(acc.max_n_plus_one_ratio, ratio)
                if confidence == "high":
                    acc.high_confidence = True
                else:
                    acc.medium_confidence = True
                    notes_needed: list[str] = []
                    if ratio < HIGH_CONFIDENCE_VARIATION_RATIO:
                        notes_needed.append(
                            f"variation ratio {ratio:.0%} below "
                            f"{HIGH_CONFIDENCE_VARIATION_RATIO:.0%}"
                        )
                    group_stmt_type = _dominant([e.statement_type for e in group])
                    if group_stmt_type != "select":
                        notes_needed.append(f"{group_stmt_type} statement type")
                    if any(e.status != "ok" for e in group):
                        notes_needed.append("contains errors")
                    group_sources = {_source_label(e) for e in group if _source_label(e)}
                    if len(group_sources) > 1:
                        notes_needed.append("multiple source locations")
                    for note in notes_needed:
                        if note not in acc.medium_confidence_notes:
                            acc.medium_confidence_notes.append(note)
                request_n_plus_one_count += 1
                request_redundant_time += redundant_time
                request_redundant_exec += redundant_exec
            elif classification == "inconclusive_repeat" and not acc.inconclusive_detail:
                acc.inconclusive_detail = reason
            acc.endpoints.add(operation)
            for e in group:
                label = _source_label(e)
                if label:
                    acc.sources.add(label)
            if len(acc.evidence) < 6:
                binding_note = f"{distinct} distinct binding(s)"
                if any(e.executemany for e in group):
                    binding_note += ", batch/executemany"
                acc.evidence.append(
                    f"request {request.id} [{operation}, {request.mapping_source}]: "
                    f"{count}x {first.statement_type or 'other'} with {binding_note} "
                    f"-> {classification}/{confidence}; {reason}"
                )

        # --- endpoint accumulation ----------------------------------------
        ep = endpoint_acc.get(operation)
        if ep is None:
            ep = {
                "endpoint": request.endpoint,
                "method": request.method,
                "request_count": 0,
                "mapping_sources": set(),
                "endpoint_sources": set(),
                "durations": [],
                "total_db_time_ms": 0.0,
                "query_count": 0,
                "max_queries_per_request": 0,
                "nplusone_occurrences": 0,
                "redundant_executions": 0,
                "redundant_db_time_ms": 0.0,
            }
            endpoint_acc[operation] = ep
        ep["request_count"] += 1
        ep["mapping_sources"].add(request.mapping_source or "unattributed")
        ep["endpoint_sources"].add(request.endpoint_source or "unattributed")
        if request.duration_ms is not None:
            ep["durations"].append(max(0.0, float(request.duration_ms)))
        ep["total_db_time_ms"] += request_db_time
        ep["query_count"] += len(events)
        ep["max_queries_per_request"] = max(ep["max_queries_per_request"], len(events))
        ep["nplusone_occurrences"] += request_n_plus_one_count
        ep["redundant_executions"] += request_redundant_exec
        ep["redundant_db_time_ms"] += request_redundant_time

        # --- query accumulation -------------------------------------------
        for event in events:
            shape_key = event.shape_key or event.sql
            duration = max(0.0, float(event.duration_ms or 0.0))
            qa = query_acc.get(shape_key)
            if qa is None:
                qa = {
                    "fingerprint": event.fingerprint,
                    "shape_key": shape_key,
                    "sql": event.sql,
                    "statement_types": [],
                    "executions": 0,
                    "request_ids": set(),
                    "binding_keys": set(),
                    "total_db_time_ms": 0.0,
                    "max_db_time_ms": 0.0,
                    "error_count": 0,
                    "executemany_count": 0,
                    "sources": set(),
                    "endpoint_usage": {},
                }
                query_acc[shape_key] = qa
            qa["statement_types"].append(event.statement_type)
            qa["executions"] += 1
            qa["request_ids"].add(request.id)
            if event.binding_key:
                qa["binding_keys"].add(event.binding_key)
            qa["total_db_time_ms"] += duration
            qa["max_db_time_ms"] = max(qa["max_db_time_ms"], duration)
            if event.status != "ok":
                qa["error_count"] += 1
            if event.executemany:
                qa["executemany_count"] += 1
            src = _source_label(event)
            if src:
                qa["sources"].add(src)
            usage_key = (operation, request.mapping_source or "unattributed")
            usage = qa["endpoint_usage"].get(usage_key)
            if usage is None:
                usage = {
                    "fingerprint": event.fingerprint,
                    "operation": operation,
                    "endpoint": request.endpoint,
                    "method": request.method,
                    "mapping_source": "observed"
                    if (request.mapping_source or "unattributed") == "observed"
                    else "unattributed",
                    "executions": 0,
                    "total_db_time_ms": 0.0,
                    "request_ids": set(),
                }
                qa["endpoint_usage"][usage_key] = usage
            usage["executions"] += 1
            usage["total_db_time_ms"] += duration
            usage["request_ids"].add(request.id)

        request_summary = RuntimeRequestSummary(
            request_id=request.id,
            operation=operation,
            endpoint=request.endpoint,
            method=request.method,
            mapping_source=request.mapping_source or "unattributed",
            backend=request.backend or "",
            duration_ms=(_r(request.duration_ms) if request.duration_ms is not None else None),
            db_time_ms=_r(request_db_time),
            db_time_share=(
                _r(request_db_time / float(request.duration_ms), 4)
                if request.duration_ms is not None and float(request.duration_ms) > 0
                else None
            ),
            query_count=len(events),
            redundant_db_time_ms=_r(request_redundant_time),
            nplusone_count=request_n_plus_one_count,
            status_code=request.status_code,
            error=bool(request.error),
        )
        request_summaries.append(request_summary)
        total_db_time += request_db_time
        if request.duration_ms is not None:
            all_durations.append(max(0.0, float(request.duration_ms)))

    # ------------------------------------------------------------------
    # Patterns
    # ------------------------------------------------------------------
    all_patterns = [
        _pattern_from_acc(acc, total_db_time, min_repetitions=min_reps)
        for acc in pattern_acc.values()
    ]
    all_patterns.sort(
        key=lambda p: (_CLASS_PRIORITY.get(p.classification, 9), -p.total_executions, p.shape_key)
    )
    nplusone_findings = [
        p
        for p in all_patterns
        if p.classification == "n_plus_one" and p.confidence in {"high", "medium"}
    ]
    nplusone_findings.sort(
        key=lambda p: (-p.redundant_db_time_ms, -p.redundant_executions, -p.total_executions, p.shape_key)
    )

    # ------------------------------------------------------------------
    # Query summaries + query->endpoint map
    # ------------------------------------------------------------------
    query_summaries: list[QuerySummary] = []
    query_endpoint_map: list[QueryEndpointUsage] = []
    for shape_key, qa in query_acc.items():
        usages: list[QueryEndpointUsage] = []
        for usage in qa["endpoint_usage"].values():
            usages.append(
                QueryEndpointUsage(
                    fingerprint=usage["fingerprint"],
                    operation=usage["operation"],
                    endpoint=usage["endpoint"],
                    method=usage["method"],
                    mapping_source=usage["mapping_source"],
                    executions=usage["executions"],
                    total_db_time_ms=_r(usage["total_db_time_ms"]),
                    requests=len(usage["request_ids"]),
                )
            )
        usages.sort(key=lambda u: (-u.executions, u.operation, u.mapping_source))
        query_endpoint_map.extend(usages)
        executions = qa["executions"]
        total = qa["total_db_time_ms"]
        query_summaries.append(
            QuerySummary(
                fingerprint=qa["fingerprint"],
                shape_key=shape_key,
                sql=qa["sql"],
                statement_type=_dominant(qa["statement_types"]),
                executions=executions,
                requests=len(qa["request_ids"]),
                distinct_bindings=len(qa["binding_keys"]),
                total_db_time_ms=_r(total),
                mean_db_time_ms=_r(total / executions) if executions else 0.0,
                max_db_time_ms=_r(qa["max_db_time_ms"]),
                error_count=qa["error_count"],
                executemany_count=qa["executemany_count"],
                sources=sorted(qa["sources"]),
                endpoints=usages,
            )
        )
    query_summaries.sort(key=lambda q: (-q.total_db_time_ms, -q.executions, q.shape_key))
    query_endpoint_map.sort(
        key=lambda u: (-u.executions, u.fingerprint, u.operation, u.mapping_source)
    )

    # ------------------------------------------------------------------
    # Endpoint summaries
    # ------------------------------------------------------------------
    endpoint_summaries: list[EndpointSummary] = []
    for operation, ep in endpoint_acc.items():
        request_count = ep["request_count"]
        durations: list[float] = ep["durations"]
        total_duration = sum(durations)
        total_ep_db = ep["total_db_time_ms"]
        endpoint_summaries.append(
            EndpointSummary(
                operation=operation,
                endpoint=ep["endpoint"],
                method=ep["method"],
                mapping_source="observed"
                if "observed" in ep["mapping_sources"]
                else "unattributed",
                endpoint_sources=sorted(ep["endpoint_sources"]),
                request_count=request_count,
                duration_observed_count=len(durations),
                request_latency_mean_ms=_r(mean(durations)) if durations else None,
                request_latency_median_ms=_r(median(durations)) if durations else None,
                request_latency_p95_ms=_r(percentile(durations, 95)) if durations else None,
                total_db_time_ms=_r(total_ep_db),
                db_time_per_request_ms=_r(total_ep_db / request_count) if request_count else 0.0,
                db_time_share_of_request_latency=(
                    _r(total_ep_db / total_duration, 4) if total_duration > 0 else None
                ),
                query_count=ep["query_count"],
                queries_per_request=_r(ep["query_count"] / request_count) if request_count else 0.0,
                max_queries_per_request=ep["max_queries_per_request"],
                nplusone_occurrences=ep["nplusone_occurrences"],
                redundant_executions=ep["redundant_executions"],
                redundant_db_time_ms=_r(ep["redundant_db_time_ms"]),
                redundant_db_time_share=(
                    _r(ep["redundant_db_time_ms"] / total_ep_db, 4) if total_ep_db > 0 else 0.0
                ),
            )
        )
    endpoint_summaries.sort(key=lambda e: (-e.total_db_time_ms, e.operation))

    # ------------------------------------------------------------------
    # Capture-level totals and notes
    # ------------------------------------------------------------------
    request_count = len(requests)
    total_latency = sum(all_durations)
    share_total = (total_db_time / total_latency) if total_latency > 0 else None
    notes: list[str] = []

    if metadata.sample_rate < 1.0 or metadata.sampled or metadata.requests_sampled_out > 0:
        notes.append(
            f"Request sampling was active (sample_rate={metadata.sample_rate:g}; "
            f"{metadata.requests_sampled_out} of {metadata.requests_observed} observed request(s) "
            "were not captured). Counts are observed counts, not extrapolated totals."
        )
    if metadata.truncated or metadata.dropped_requests or metadata.dropped_events:
        notes.append(
            f"Capture was truncated (dropped {metadata.dropped_requests} request(s), "
            f"{metadata.dropped_events} event(s)); analysis covers recorded data only."
        )
    if request_count == 0:
        notes.append("Capture contains no recorded requests; analysis is empty.")
    if not metadata.capture_source:
        notes.append(
            "Source location capture was disabled (capture_source=false); findings carry no "
            "application file/line evidence."
        )
    notes.append(
        f"N+1 detection is heuristic: a query shape must execute >= {min_reps} times in one "
        f"request with >= {min_distinct} distinct bindings and variation ratio >= "
        f"{MINIMUM_VARIATION_RATIO:.0%}. Constant, batched and weakly-varying repeats are excluded; "
        "legitimate per-item loops can still qualify."
    )
    notes.append(
        "Endpoint attribution uses observed request scopes only (no static inference). Database "
        "time is client-observed around executions and includes driver/network overhead; summed DB "
        "time can overlap under concurrency and correlation with request latency is not causation."
    )
    unattributed = sum(1 for r in requests if (r.mapping_source or "unattributed") != "observed")
    if unattributed:
        notes.append(
            f"{unattributed} request(s) had no observed endpoint mapping and are grouped as "
            "(unattributed)."
        )
    if requests and not all_durations:
        notes.append(
            "No request durations were observed; request-latency correlation is unavailable."
        )
    if metadata.internal_errors:
        notes.append(
            f"Recorder isolated {metadata.internal_errors} internal error(s); some observations "
            "may be missing."
        )

    summary = (
        f"{request_count} request(s), {total_events} query execution(s), "
        f"{len(nplusone_findings)} N+1 candidate(s); "
        f"{total_db_time:.1f} ms observed DB time."
    )
    if request_count == 0 and metadata.requests_observed:
        summary = (
            f"0 recorded request(s) ({metadata.requests_observed} observed, "
            f"{metadata.requests_sampled_out} sampled out, {metadata.dropped_requests} dropped)."
        )

    return RuntimeAnalysis(
        id="rta_" + uuid.uuid4().hex[:12],
        capture_id=capture.id,
        created_at=_utcnow(),
        project=capture.project,
        service=metadata.service,
        environment=metadata.environment,
        git_commit=metadata.git_commit,
        git_branch=metadata.git_branch,
        thresholds={
            "min_repetitions": min_reps,
            "min_distinct_bindings": min_distinct,
            "minimum_variation_ratio": MINIMUM_VARIATION_RATIO,
            "high_confidence_variation_ratio": HIGH_CONFIDENCE_VARIATION_RATIO,
            "sample_rate": metadata.sample_rate,
            "capture_source": metadata.capture_source,
            "max_events": metadata.max_events,
            "max_requests": metadata.max_requests,
        },
        summary=summary,
        request_count=request_count,
        query_count=total_events,
        total_db_time_ms=_r(total_db_time),
        total_request_latency_ms=_r(total_latency),
        duration_observed_requests=len(all_durations),
        db_time_share_of_request_latency=_r(share_total, 4) if share_total is not None else None,
        endpoints=endpoint_summaries,
        queries=query_summaries,
        query_endpoint_map=query_endpoint_map,
        requests=request_summaries,
        nplusone_findings=nplusone_findings,
        repeated_patterns=all_patterns,
        notes=notes,
    )


__all__ = [
    "DEFAULT_MIN_DISTINCT_BINDINGS",
    "DEFAULT_MIN_REPETITIONS",
    "HIGH_CONFIDENCE_VARIATION_RATIO",
    "MINIMUM_VARIATION_RATIO",
    "analyze_capture",
]
