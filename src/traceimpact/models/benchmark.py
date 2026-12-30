"""Benchmark result models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, Field

from traceimpact.models.plan import PlanIR


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LatencyStats(BaseModel):
    count: int = 0
    min_ms: float = 0.0
    mean_ms: float = 0.0
    median_ms: float = 0.0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    max_ms: float = 0.0
    stdev_ms: float = 0.0


class BufferStats(BaseModel):
    shared_hit: int = 0
    shared_read: int = 0
    shared_dirtied: int = 0
    shared_written: int = 0
    local_hit: int = 0
    local_read: int = 0
    temp_read: int = 0
    temp_written: int = 0

    @property
    def total_reads(self) -> int:
        return self.shared_read + self.local_read + self.temp_read

    @property
    def total_hits(self) -> int:
        return self.shared_hit + self.local_hit


class QueryMetrics(BaseModel):
    """Measured performance for one query (one parameter set)."""

    query_id: str
    query_fingerprint: str = ""
    query_name: Optional[str] = None
    sql: str = ""
    normalized_sql: str = ""
    params: dict[str, Any] = Field(default_factory=dict)
    iterations: int = 0
    warmup: int = 0
    concurrency: int = 1
    latencies_ms: list[float] = Field(default_factory=list)
    stats: LatencyStats = Field(default_factory=LatencyStats)
    plan: Optional[PlanIR] = None
    buffers: Optional[BufferStats] = None
    execution_time_ms: Optional[float] = None
    planning_time_ms: Optional[float] = None
    rows_returned: Optional[float] = None
    throughput_qps: Optional[float] = None
    error: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def success(self) -> bool:
        return self.error is None and self.stats.count > 0


class BenchmarkRun(BaseModel):
    """A complete benchmark run across a set of queries."""

    id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    kind: str = "benchmark"  # benchmark | analyze | gate
    environment: str = "local"
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    schema_version: Optional[str] = None
    config_hash: Optional[str] = None
    dataset_size: Optional[int] = None
    concurrency: int = 1
    queries: list[QueryMetrics] = Field(default_factory=list)
    duration_ms: float = 0.0
    metadata: dict[str, Any] = Field(default_factory=dict)

    def by_query(self) -> dict[str, QueryMetrics]:
        return {q.query_id: q for q in self.queries}

    def failures(self) -> list[QueryMetrics]:
        return [q for q in self.queries if q.error is not None]
