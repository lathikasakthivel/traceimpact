"""Application runtime observation and analysis models.

These models are the local, privacy-preserving record of what an application
executed inside a request: normalised SQL shapes, opaque binding tokens,
timings, optional source locations and observed endpoint labels. They are
intentionally separate from benchmark/baseline models: a runtime capture is
evidence about application behaviour, not a SQL benchmark.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from traceimpact.models.benchmark import utcnow


class RuntimeSource(BaseModel):
    """Best-effort application source location captured for a query."""

    file: str
    line: Optional[int] = None
    function: Optional[str] = None


class QueryEvent(BaseModel):
    """One observed database execution inside a request."""

    seq: int
    sql: str  # normalised SQL only; literals/placeholders are replaced
    fingerprint: str
    shape_key: str = ""  # normalised SQL with IN-list cardinality collapsed
    statement_type: str = "other"  # select | insert | update | delete | other
    bindings: int = 0  # number of bound parameters, never their values
    binding_key: str = ""  # opaque keyed token; groups equal raw SQL + bindings
    executemany: bool = False
    duration_ms: float = 0.0
    rows: Optional[int] = None
    status: str = "ok"  # ok | error
    error_type: Optional[str] = None
    source: Optional[RuntimeSource] = None
    orm: Optional[str] = None
    driver: Optional[str] = None


class RuntimeRequest(BaseModel):
    """One observed request scope (or a single unscoped query)."""

    id: str
    endpoint: Optional[str] = None
    method: Optional[str] = None
    endpoint_source: str = "unattributed"  # explicit | framework_route | path_template | unattributed
    mapping_source: str = "unattributed"  # observed | unattributed
    status_code: Optional[int] = None
    started_at: datetime = Field(default_factory=utcnow)
    duration_ms: Optional[float] = None
    error: bool = False
    backend: Optional[str] = None  # optional app operation/feature label
    attributes: dict[str, str] = Field(default_factory=dict)
    queries: list[QueryEvent] = Field(default_factory=list)


class RuntimeCaptureMetadata(BaseModel):
    """Capture-level context; contains no connection strings or secrets."""

    service: str = "app"
    environment: str = "local"
    app_version: Optional[str] = None
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    python_version: str = ""
    platform: str = ""
    framework: Optional[str] = None
    orm: Optional[str] = None
    driver: Optional[str] = None
    sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    sampled: bool = False
    max_events: int = 0
    max_requests: int = 0
    capture_source: bool = False
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: Optional[datetime] = None
    requests_observed: int = 0
    requests_sampled_out: int = 0
    events_recorded: int = 0
    dropped_requests: int = 0
    dropped_events: int = 0
    internal_errors: int = 0
    truncated: bool = False
    notes: list[str] = Field(default_factory=list)
    attributes: dict[str, str] = Field(default_factory=dict)


class RuntimeCapture(BaseModel):
    """Serialisable application runtime capture (the local capture contract)."""

    schema_version: int = 1
    id: str = ""
    project: Optional[str] = None
    metadata: RuntimeCaptureMetadata = Field(default_factory=RuntimeCaptureMetadata)
    requests: list[RuntimeRequest] = Field(default_factory=list)


class RepeatedPattern(BaseModel):
    """A query shape executed repeatedly within requests.

    ``RepeatedPattern`` is used both for aggregate N+1 findings and for the
    broader repeated-pattern inventory (constant repeats, below-threshold
    groups, batched statements, inconclusive variation). Only entries with
    ``classification == 'n_plus_one'`` appear in ``nplusone_findings``.
    """

    fingerprint: str
    shape_key: str
    sql: str
    statement_type: str = "other"
    classification: str = "inconclusive_repeat"
    confidence: str = "low"  # high | medium | low
    occurrences: int = 0  # requests where the shape executed >= 2 times
    total_executions: int = 0
    max_executions_per_request: int = 0
    distinct_bindings: int = 0
    max_distinct_bindings_per_request: int = 0
    total_db_time_ms: float = 0.0
    median_db_time_ms: float = 0.0
    redundant_executions: int = 0
    redundant_db_time_ms: float = 0.0
    share_of_db_time: float = 0.0
    endpoints: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)
    explanation: str = ""


class QueryEndpointUsage(BaseModel):
    """Observed query-to-endpoint usage (runtime observation, not inference)."""

    fingerprint: str
    operation: str
    endpoint: Optional[str] = None
    method: Optional[str] = None
    mapping_source: str = "observed"  # observed | unattributed
    executions: int = 0
    total_db_time_ms: float = 0.0
    requests: int = 0


class QuerySummary(BaseModel):
    """Aggregate view of one query shape across the capture."""

    fingerprint: str
    shape_key: str
    sql: str
    statement_type: str = "other"
    executions: int = 0
    requests: int = 0
    distinct_bindings: int = 0
    total_db_time_ms: float = 0.0
    mean_db_time_ms: float = 0.0
    max_db_time_ms: float = 0.0
    error_count: int = 0
    executemany_count: int = 0
    sources: list[str] = Field(default_factory=list)
    endpoints: list[QueryEndpointUsage] = Field(default_factory=list)


class EndpointSummary(BaseModel):
    """Aggregate view of one observed endpoint/operation."""

    operation: str
    endpoint: Optional[str] = None
    method: Optional[str] = None
    mapping_source: str = "observed"  # observed | unattributed
    endpoint_sources: list[str] = Field(default_factory=list)
    request_count: int = 0
    duration_observed_count: int = 0
    request_latency_mean_ms: Optional[float] = None
    request_latency_median_ms: Optional[float] = None
    request_latency_p95_ms: Optional[float] = None
    total_db_time_ms: float = 0.0
    db_time_per_request_ms: float = 0.0
    db_time_share_of_request_latency: Optional[float] = None
    query_count: int = 0
    queries_per_request: float = 0.0
    max_queries_per_request: int = 0
    nplusone_occurrences: int = 0
    redundant_executions: int = 0
    redundant_db_time_ms: float = 0.0
    redundant_db_time_share: float = 0.0


class RuntimeRequestSummary(BaseModel):
    """Per-request correlation summary (observed timings only)."""

    request_id: str
    operation: str
    endpoint: Optional[str] = None
    method: Optional[str] = None
    mapping_source: str = "observed"
    backend: str = ""  # e.g. customer_orders_n_plus_one when supplied by app context
    duration_ms: Optional[float] = None
    db_time_ms: float = 0.0
    db_time_share: Optional[float] = None
    query_count: int = 0
    redundant_db_time_ms: float = 0.0
    nplusone_count: int = 0
    status_code: Optional[int] = None
    error: bool = False


class RuntimeAnalysis(BaseModel):
    """Analysis of one runtime capture."""

    id: str = ""
    capture_id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    project: Optional[str] = None
    service: str = "app"
    environment: str = "local"
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    thresholds: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    request_count: int = 0
    query_count: int = 0
    total_db_time_ms: float = 0.0
    total_request_latency_ms: float = 0.0
    duration_observed_requests: int = 0
    db_time_share_of_request_latency: Optional[float] = None
    endpoints: list[EndpointSummary] = Field(default_factory=list)
    queries: list[QuerySummary] = Field(default_factory=list)
    query_endpoint_map: list[QueryEndpointUsage] = Field(default_factory=list)
    requests: list[RuntimeRequestSummary] = Field(default_factory=list)
    nplusone_findings: list[RepeatedPattern] = Field(default_factory=list)
    repeated_patterns: list[RepeatedPattern] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class RuntimeEndpointComparison(BaseModel):
    """Before/after comparison for one observed endpoint/operation."""

    operation: str
    endpoint: Optional[str] = None
    method: Optional[str] = None
    mapping_source: str = "observed"
    before_requests: int = 0
    after_requests: int = 0
    before_queries_per_request: Optional[float] = None
    after_queries_per_request: Optional[float] = None
    queries_per_request_delta_pct: Optional[float] = None
    before_db_time_per_request_ms: Optional[float] = None
    after_db_time_per_request_ms: Optional[float] = None
    db_time_delta_pct: Optional[float] = None
    before_latency_median_ms: Optional[float] = None
    after_latency_median_ms: Optional[float] = None
    latency_delta_pct: Optional[float] = None
    before_latency_p95_ms: Optional[float] = None
    after_latency_p95_ms: Optional[float] = None
    latency_p95_delta_pct: Optional[float] = None
    nplusone_before: int = 0
    nplusone_after: int = 0
    redundant_db_time_before_ms: float = 0.0
    redundant_db_time_after_ms: float = 0.0
    verdict: str = "inconclusive"  # improved | regressed | mixed | unchanged | inconclusive | not_comparable
    evidence: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RuntimeComparisonReport(BaseModel):
    """Comparison of a before and an after runtime capture."""

    id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    before_capture_id: str = ""
    after_capture_id: str = ""
    before_label: Optional[str] = None
    after_label: Optional[str] = None
    service_before: str = ""
    service_after: str = ""
    environment_before: str = ""
    environment_after: str = ""
    git_commit_before: Optional[str] = None
    git_commit_after: Optional[str] = None
    min_requests: int = 3
    latency_threshold_pct: float = 20.0
    verdict: str = "inconclusive"
    summary: str = ""
    endpoints: list[RuntimeEndpointComparison] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def operation_label(method: Optional[str], endpoint: Optional[str]) -> str:
    """Human label for an observed endpoint/operation."""
    if endpoint:
        return f"{method.upper()} {endpoint}" if method else endpoint
    if method:
        return f"{method.upper()} (unattributed)"
    return "(unattributed)"


__all__ = [
    "EndpointSummary",
    "QueryEndpointUsage",
    "QueryEvent",
    "QuerySummary",
    "RepeatedPattern",
    "RuntimeAnalysis",
    "RuntimeCapture",
    "RuntimeCaptureMetadata",
    "RuntimeComparisonReport",
    "RuntimeEndpointComparison",
    "RuntimeRequest",
    "RuntimeRequestSummary",
    "RuntimeSource",
    "operation_label",
]
