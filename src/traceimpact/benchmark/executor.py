"""Query execution benchmark executor.

Measures individual queries with warmup iterations, repeated timed runs and
optional concurrency. Plans are captured separately with ``EXPLAIN ANALYZE``
inside a rolled-back transaction so DML benchmarks are side-effect free.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.analysis.statistics import latency_stats, remove_outliers_iqr
from traceimpact.models.benchmark import BufferStats, QueryMetrics
from traceimpact.models.query import Query
from traceimpact.sql.parser import to_psycopg_sql


@dataclass
class ExecutorOptions:
    iterations: int = 20
    warmup: int = 3
    concurrency: int = 1
    capture_plan: bool = True
    capture_buffers: bool = True
    trim_outliers: bool = True
    timeout_ms: int = 120_000
    profile: str = "standard"
    cache_mode: str = "warm"


_CACHE_NOTES = {
    "warm": "warm cache: warm-up iterations ran on a persistent connection; shared buffers are retained.",
    "cold": "session-cold approximation: DISCARD ALL ran before warm-up; shared buffers and OS page cache were not flushed.",
}


def bind_sql(query: Query, params: dict[str, Any]) -> str:
    """Convert ``:name`` placeholders to psycopg2 named placeholders."""
    return to_psycopg_sql(query.sql)


def _bound_params(params: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in params.items() if v is not None}


def benchmark_query(
    adapter: DatabaseAdapter,
    query: Query,
    params: Optional[dict[str, Any]] = None,
    *,
    options: Optional[ExecutorOptions] = None,
    adapter_factory: Optional[Callable[[], DatabaseAdapter]] = None,
) -> QueryMetrics:
    """Benchmark a single query and parameter combination.

    ``adapter`` is used for the plan capture. When ``concurrency > 1`` the
    caller must supply ``adapter_factory`` so each worker thread gets its own
    connection.
    """
    opts = options or ExecutorOptions()
    params = params or {}
    psycopg_sql = bind_sql(query, params)
    bound = _bound_params(params)

    cache_mode = str(opts.cache_mode or "warm").strip().lower()
    if cache_mode == "session_cold":
        cache_mode = "cold"
    metrics = QueryMetrics(
        query_id=query.id,
        query_fingerprint=query.fingerprint,
        query_name=query.name,
        sql=query.sql,
        normalized_sql=query.normalized_sql,
        params=dict(params),
        iterations=opts.iterations,
        warmup=opts.warmup,
        concurrency=opts.concurrency,
        metadata={
            "profile": opts.profile,
            "cache_mode": cache_mode,
            "cache_note": _CACHE_NOTES.get(cache_mode, ""),
            "trim_outliers": bool(opts.trim_outliers),
            "measured_iterations": max(opts.iterations, 1),
        },
    )

    # ---- plan capture ------------------------------------------------------
    if opts.capture_plan:
        try:
            plan = adapter.explain(
                psycopg_sql,
                bound,
                analyze=True,
                buffers=opts.capture_buffers,
                rollback=True,
            )
            metrics.plan = plan
            metrics.execution_time_ms = plan.execution_time_ms
            metrics.planning_time_ms = plan.planning_time_ms
            if opts.capture_buffers:
                totals = plan.buffer_totals()
                metrics.buffers = BufferStats(
                    shared_hit=totals["shared_hit"],
                    shared_read=totals["shared_read"],
                    shared_dirtied=totals["shared_dirtied"],
                    shared_written=totals["shared_written"],
                    local_hit=totals["local_hit"],
                    local_read=totals["local_read"],
                    temp_read=totals["temp_read"],
                    temp_written=totals["temp_written"],
                )
            if plan.root.has_actuals:
                metrics.rows_returned = plan.root.total_actual_rows
        except Exception as exc:  # plan failure should not hide measurement errors
            metrics.metadata["plan_error"] = str(exc)
            # If the query itself is invalid, surface it as an error now.
            if "syntax error" in str(exc).lower() or "does not exist" in str(exc).lower():
                metrics.error = str(exc)
                return metrics

    # ---- cache policy ------------------------------------------------------
    if cache_mode == "cold":
        try:
            adapter.execute("DISCARD ALL")
        except Exception as exc:  # best-effort: record rather than fail the run
            metrics.metadata["cache_reset_error"] = str(exc)

    # ---- warmup ------------------------------------------------------------
    try:
        for _ in range(max(opts.warmup, 0)):
            adapter.measure(psycopg_sql, bound)
    except Exception as exc:
        metrics.error = str(exc)
        return metrics

    # ---- measured iterations ----------------------------------------------
    latencies: list[float] = []
    rows_last: Optional[int] = None
    try:
        if opts.concurrency <= 1:
            for _ in range(max(opts.iterations, 1)):
                measurement = adapter.measure(psycopg_sql, bound)
                latencies.append(measurement.latency_ms)
                rows_last = measurement.rows_returned
        else:
            if adapter_factory is None:
                raise ValueError("adapter_factory is required when concurrency > 1")
            latencies, rows_last = _run_concurrent(
                adapter_factory,
                psycopg_sql,
                bound,
                concurrency=opts.concurrency,
                total_iterations=max(opts.iterations, 1),
            )
    except Exception as exc:
        metrics.error = str(exc)
        return metrics

    if not latencies:
        metrics.error = "No latency samples were collected."
        return metrics

    raw_latencies = list(latencies)
    used = remove_outliers_iqr(latencies) if opts.trim_outliers and len(latencies) >= 8 else latencies
    if not used:
        used = latencies

    metrics.latencies_ms = [round(v, 4) for v in raw_latencies]
    metrics.stats = latency_stats(used)
    metrics.metadata["trimmed_samples"] = len(used)
    metrics.metadata["raw_samples"] = len(raw_latencies)
    metrics.metadata["outliers_removed"] = len(raw_latencies) - len(used)
    if rows_last is not None:
        metrics.rows_returned = rows_last

    total_time_s = sum(raw_latencies) / 1000.0
    if total_time_s > 0:
        metrics.throughput_qps = round(len(raw_latencies) / total_time_s, 2)
    if metrics.buffers is not None and opts.iterations > 0:
        # Buffer totals come from a single EXPLAIN ANALYZE run.
        metrics.metadata["buffers_source"] = "explain_analyze"
    return metrics


def _run_concurrent(
    adapter_factory: Callable[[], DatabaseAdapter],
    sql: str,
    params: dict[str, Any],
    *,
    concurrency: int,
    total_iterations: int,
) -> tuple[list[float], Optional[int]]:
    """Run iterations across worker threads, each with its own adapter."""
    per_worker = max(1, total_iterations // concurrency)
    latencies: list[float] = []
    lock = threading.Lock()
    errors: list[BaseException] = []
    rows_seen: list[int] = []

    def worker() -> None:
        adapter = adapter_factory()
        try:
            adapter.connect()
            local: list[float] = []
            local_rows: Optional[int] = None
            for _ in range(per_worker):
                measurement = adapter.measure(sql, params)
                local.append(measurement.latency_ms)
                local_rows = measurement.rows_returned
            with lock:
                latencies.extend(local)
                if local_rows is not None:
                    rows_seen.append(local_rows)
        except BaseException as exc:  # noqa: BLE001 - propagated below
            with lock:
                errors.append(exc)
        finally:
            try:
                adapter.close()
            except Exception:
                pass

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return latencies, (rows_seen[-1] if rows_seen else None)


def summarize_latencies(latencies: list[float]) -> dict[str, float]:
    """Small helper for quick summaries in workload replay."""
    if not latencies:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0}
    ordered = sorted(latencies)
    stats = latency_stats(ordered)
    return {
        "count": stats.count,
        "mean": stats.mean_ms,
        "median": stats.median_ms,
        "p50": stats.p50_ms,
        "p95": stats.p95_ms,
        "p99": stats.p99_ms,
        "min": stats.min_ms,
        "max": stats.max_ms,
        "stdev": stats.stdev_ms,
    }
