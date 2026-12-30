"""Content-addressable baseline identity and construction helpers."""

from __future__ import annotations

import hashlib
from typing import Optional

from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BenchmarkRun, QueryMetrics


def compute_baseline_id(
    *,
    query_fingerprint: str,
    plan_fingerprint: Optional[str],
    git_commit: Optional[str],
    environment: Optional[str],
    schema_version: Optional[str],
    config_hash: Optional[str],
    query_id: str = "",
) -> str:
    """Content-addressed baseline id.

    Identical inputs always map to the same id, so re-saving an unchanged
    baseline is idempotent. Changing the query, plan, commit, environment,
    schema, config or query identity (e.g. a different parameter-set variant
    such as ``orders_by_customer#1`` vs ``#2``) produces a new id.
    """
    payload = "|".join(
        [
            query_id or "",
            query_fingerprint or "",
            plan_fingerprint or "",
            git_commit or "",
            environment or "",
            schema_version or "",
            config_hash or "",
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def compute_impact_id(
    *,
    schema_version: str,
    previous_schema_version: Optional[str],
    git_commit: Optional[str],
    query_fingerprints: list[str],
    changes: list[str],
) -> str:
    """Content-addressed id for a change-impact analysis.

    Re-analysing the same schema version / change set / query workload yields
    the same id, so persistence is idempotent and version history is stable.
    """
    payload = "|".join(
        [
            schema_version or "",
            previous_schema_version or "",
            git_commit or "",
            ",".join(sorted(query_fingerprints)),
            ",".join(sorted(changes)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def baseline_from_metrics(metrics: QueryMetrics, run: BenchmarkRun, *, label: Optional[str] = None) -> Baseline:
    """Build a :class:`Baseline` from a benchmarked query."""
    plan_fingerprint = metrics.plan.plan_fingerprint() if metrics.plan is not None else None
    baseline_id = compute_baseline_id(
        query_fingerprint=metrics.query_fingerprint,
        plan_fingerprint=plan_fingerprint,
        git_commit=run.git_commit,
        environment=run.environment,
        schema_version=run.schema_version,
        config_hash=run.config_hash,
        query_id=metrics.query_id,
    )
    return Baseline(
        id=baseline_id,
        label=label,
        query_fingerprint=metrics.query_fingerprint,
        query_id=metrics.query_id,
        query_name=metrics.query_name,
        sql=metrics.sql,
        normalized_sql=metrics.normalized_sql,
        environment=run.environment,
        git_commit=run.git_commit,
        git_branch=run.git_branch,
        schema_version=run.schema_version,
        config_hash=run.config_hash,
        dataset_size=run.dataset_size,
        concurrency=run.concurrency,
        plan=metrics.plan,
        plan_fingerprint=plan_fingerprint,
        stats=metrics.stats,
        buffers=metrics.buffers,
        execution_time_ms=metrics.execution_time_ms,
        planning_time_ms=metrics.planning_time_ms,
        rows_returned=metrics.rows_returned,
        latencies_ms=list(metrics.latencies_ms),
        metadata={
            "params": metrics.params,
            "iterations": metrics.iterations,
            "warmup": metrics.warmup,
            "query_name": metrics.query_name,
            "run_id": run.id,
            "profile": (run.metadata.get("benchmark_policy") or {}).get("profile")
            if isinstance(run.metadata, dict)
            else None,
            "cache_mode": metrics.metadata.get("cache_mode"),
            "environment": run.metadata.get("environment") if isinstance(run.metadata, dict) else None,
        },
    )
