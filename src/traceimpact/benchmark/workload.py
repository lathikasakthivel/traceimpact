"""Workload intelligence: profile real query traffic and replay it.

Profiling reads ``pg_stat_statements`` (when installed) and normalises entries
into :class:`WorkloadProfile`. Replay executes captured statements with
configurable concurrency to reproduce production-like load in isolation.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.errors import AdapterError
from traceimpact.models.workload import WorkloadEntry, WorkloadProfile, WorkloadReplayResult
from traceimpact.sql.parser import fingerprint_sql, normalize_sql


def profile_workload(
    adapter: DatabaseAdapter,
    *,
    limit: int = 50,
    min_calls: int = 1,
    environment: str = "local",
) -> WorkloadProfile:
    """Capture the top queries from ``pg_stat_statements``."""
    if not adapter.has_extension("pg_stat_statements"):
        raise AdapterError(
            "pg_stat_statements is not installed in this database.",
            hint="Run: CREATE EXTENSION pg_stat_statements; and add pg_stat_statements to shared_preload_libraries.",
        )

    # PostgreSQL 13+ uses total_exec_time / mean_exec_time; older versions used total_time.
    columns_v13 = {
        "total": "total_exec_time",
        "mean": "mean_exec_time",
        "min": "min_exec_time",
        "max": "max_exec_time",
        "stddev": "stddev_exec_time",
    }
    columns_v12 = {
        "total": "total_time",
        "mean": "mean_time",
        "min": "min_time",
        "max": "max_time",
        "stddev": "stddev_time",
    }
    version_num = getattr(adapter, "server_version_num", 130000) or 130000
    cols = columns_v13 if version_num >= 130000 else columns_v12

    query = f"""
        SELECT
            queryid,
            query,
            calls,
            {cols['total']} AS total_time,
            {cols['mean']} AS mean_time,
            {cols['min']} AS min_time,
            {cols['max']} AS max_time,
            {cols['stddev']} AS stddev_time,
            rows,
            shared_blks_hit,
            shared_blks_read,
            shared_blks_dirtied,
            shared_blks_written,
            temp_blks_read,
            temp_blks_written
        FROM pg_stat_statements
        WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND query NOT ILIKE '%%pg_stat_statements%%'
          AND calls >= %(min_calls)s
        ORDER BY {cols['total']} DESC
        LIMIT %(limit)s
    """
    rows = adapter.execute(query, {"limit": limit, "min_calls": min_calls})

    entries: list[WorkloadEntry] = []
    total_time = 0.0
    total_calls = 0
    for row in rows:
        (
            queryid,
            sql_text,
            calls,
            total_exec,
            mean_exec,
            min_exec,
            max_exec,
            stddev_exec,
            result_rows,
            hit,
            read,
            dirtied,
            written,
            temp_read,
            temp_written,
        ) = row
        normalized = normalize_sql(sql_text)
        entry = WorkloadEntry(
            queryid=int(queryid) if queryid is not None else None,
            fingerprint=fingerprint_sql(sql_text),
            query=sql_text,
            normalized_sql=normalized,
            calls=int(calls or 0),
            total_exec_time_ms=float(total_exec or 0.0),
            mean_exec_time_ms=float(mean_exec or 0.0),
            min_exec_time_ms=float(min_exec) if min_exec is not None else None,
            max_exec_time_ms=float(max_exec) if max_exec is not None else None,
            stddev_exec_time_ms=float(stddev_exec) if stddev_exec is not None else None,
            rows=int(result_rows or 0),
            shared_blks_hit=int(hit or 0),
            shared_blks_read=int(read or 0),
            shared_blks_dirtied=int(dirtied or 0),
            shared_blks_written=int(written or 0),
            temp_blks_read=int(temp_read or 0),
            temp_blks_written=int(temp_written or 0),
        )
        entries.append(entry)
        total_time += entry.total_exec_time_ms
        total_calls += entry.calls

    total_buffers = sum(e.shared_blks_hit + e.shared_blks_read for e in entries) or 1
    for entry in entries:
        entry.total_time_share = round(entry.total_exec_time_ms / total_time * 100.0, 2) if total_time else 0.0
        entry.buffer_share = (
            round((entry.shared_blks_hit + entry.shared_blks_read) / total_buffers * 100.0, 2)
            if total_buffers
            else 0.0
        )

    return WorkloadProfile(
        environment=environment,
        captured_at=datetime.now(timezone.utc).isoformat(),
        entries=entries,
        total_exec_time_ms=total_time,
        total_calls=total_calls,
        notes=[
            "Shares are computed over the captured top entries, not the entire server workload."
        ],
    )


_NON_REPLAYABLE_PREFIXES = (
    # session / transaction control
    "copy ", "vacuum", "analyze", "analyse", "set ", "show ", "reset ",
    "begin", "commit", "rollback", "end", "savepoint", "release ",
    "prepare ", "execute ", "deallocate", "listen ", "unlisten ",
    # schema and data-definition statements: replay measures query traffic only
    "create ", "alter ", "drop ", "truncate ", "comment ", "grant ", "revoke ",
    "refresh ", "reindex ", "cluster ", "lock ", "discard ",
)


def replayable_entries(entries: list[WorkloadEntry]) -> list[WorkloadEntry]:
    """Filter out statements that cannot be replayed safely without bind parameters.

    Statements with bind parameters (``$1``…) cannot be executed as-is, and
    session control or DDL statements are excluded so replay only exercises
    query traffic (replayed writes are rolled back by the adapter).
    """
    replayable: list[WorkloadEntry] = []
    for entry in entries:
        sql = entry.query.strip()
        if not sql:
            continue
        if "$1" in sql or "$2" in sql:
            continue
        if sql.lower().startswith(_NON_REPLAYABLE_PREFIXES):
            continue
        replayable.append(entry)
    return replayable


def replay_workload(
    adapter_factory: Callable[[], DatabaseAdapter],
    entries: list[WorkloadEntry],
    *,
    concurrency: int = 1,
    iterations: int = 1,
    duration_s: Optional[float] = None,
) -> WorkloadReplayResult:
    """Replay workload statements with ``concurrency`` workers.

    Each worker gets its own adapter. Statements are executed and rolled back
    by ``adapter.measure`` so replayed DML does not persist.
    """
    replay = replayable_entries(entries)
    if not replay:
        return WorkloadReplayResult(workload_size=0, concurrency=concurrency, errors=0)

    latencies: list[float] = []
    per_query: dict[str, list[float]] = {}
    errors = 0
    lock = threading.Lock()
    stop_at = time.perf_counter() + duration_s if duration_s else None
    counter = [0]
    total_planned = max(1, iterations * len(replay) * concurrency)

    def worker() -> None:
        nonlocal errors
        adapter = adapter_factory()
        try:
            adapter.connect()
            while True:
                if stop_at is not None and time.perf_counter() >= stop_at:
                    break
                with lock:
                    if stop_at is None and counter[0] >= total_planned:
                        break
                    index = counter[0]
                    counter[0] += 1
                entry = replay[index % len(replay)]
                try:
                    measurement = adapter.measure(entry.query)
                    with lock:
                        latencies.append(measurement.latency_ms)
                        per_query.setdefault(entry.fingerprint or entry.query[:60], []).append(measurement.latency_ms)
                except Exception:
                    with lock:
                        errors += 1
        finally:
            try:
                adapter.close()
            except Exception:
                pass

    started = time.perf_counter()
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(max(1, concurrency))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    duration_ms = (time.perf_counter() - started) * 1000.0

    from traceimpact.analysis.statistics import latency_stats

    stats = latency_stats(latencies)
    per_query_summary = {}
    for fp, values in per_query.items():
        s = latency_stats(values)
        per_query_summary[fp] = {
            "count": s.count,
            "mean_ms": round(s.mean_ms, 3),
            "p95_ms": round(s.p95_ms, 3),
            "p99_ms": round(s.p99_ms, 3),
        }
    return WorkloadReplayResult(
        workload_size=len(replay),
        concurrency=concurrency,
        iterations=iterations,
        duration_ms=round(duration_ms, 2),
        throughput_qps=round(len(latencies) / (duration_ms / 1000.0), 2) if duration_ms > 0 else 0.0,
        latencies_ms=[round(v, 4) for v in latencies],
        p50_ms=round(stats.p50_ms, 4),
        p95_ms=round(stats.p95_ms, 4),
        p99_ms=round(stats.p99_ms, 4),
        errors=errors,
        per_query=per_query_summary,
    )
