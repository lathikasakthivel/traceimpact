"""Baseline models: versioned performance snapshots tied to Git + schema + environment."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from traceimpact.models.benchmark import BufferStats, LatencyStats, utcnow
from traceimpact.models.plan import PlanIR


class Baseline(BaseModel):
    """A stored baseline for one query.

    The baseline id is content-addressable over the query fingerprint, plan
    fingerprint, Git commit, environment, schema version and config hash.
    """

    id: str
    created_at: datetime = Field(default_factory=utcnow)
    label: Optional[str] = None
    query_fingerprint: str
    query_id: str
    query_name: Optional[str] = None
    sql: str
    normalized_sql: str = ""
    environment: str = "local"
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    schema_version: Optional[str] = None
    config_hash: Optional[str] = None
    dataset_size: Optional[int] = None
    concurrency: int = 1
    plan: Optional[PlanIR] = None
    plan_fingerprint: Optional[str] = None
    stats: LatencyStats = Field(default_factory=LatencyStats)
    buffers: Optional[BufferStats] = None
    execution_time_ms: Optional[float] = None
    planning_time_ms: Optional[float] = None
    rows_returned: Optional[float] = None
    latencies_ms: list[float] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BaselineSummary(BaseModel):
    """Lightweight baseline listing entry."""

    id: str
    label: Optional[str] = None
    query_fingerprint: str
    query_name: Optional[str] = None
    environment: str
    git_branch: Optional[str] = None
    git_commit: Optional[str] = None
    schema_version: Optional[str] = None
    p95_ms: float = 0.0
    created_at: datetime
