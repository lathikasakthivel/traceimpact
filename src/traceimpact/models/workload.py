"""Workload intelligence models."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class WorkloadEntry(BaseModel):
    """One normalised query shape from pg_stat_statements."""

    queryid: Optional[int] = None
    fingerprint: str = ""
    query: str = ""
    normalized_sql: str = ""
    calls: int = 0
    total_exec_time_ms: float = 0.0
    mean_exec_time_ms: float = 0.0
    min_exec_time_ms: Optional[float] = None
    max_exec_time_ms: Optional[float] = None
    stddev_exec_time_ms: Optional[float] = None
    rows: int = 0
    shared_blks_hit: int = 0
    shared_blks_read: int = 0
    shared_blks_dirtied: int = 0
    shared_blks_written: int = 0
    temp_blks_read: int = 0
    temp_blks_written: int = 0
    total_time_share: float = 0.0
    buffer_share: float = 0.0


class WorkloadProfile(BaseModel):
    environment: str = "local"
    captured_at: str = ""
    entries: list[WorkloadEntry] = Field(default_factory=list)
    total_exec_time_ms: float = 0.0
    total_calls: int = 0
    notes: list[str] = Field(default_factory=list)


class WorkloadReplayResult(BaseModel):
    """Result of replaying a workload with concurrency."""

    workload_size: int = 0
    concurrency: int = 1
    iterations: int = 0
    duration_ms: float = 0.0
    throughput_qps: float = 0.0
    latencies_ms: list[float] = Field(default_factory=list)
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    errors: int = 0
    per_query: dict[str, Any] = Field(default_factory=dict)
