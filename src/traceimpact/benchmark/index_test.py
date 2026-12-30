"""Isolated index testing: measure a candidate index's read benefit and write cost.

``traceimpact index test`` runs the relevant queries on a throw-away database
(scratch or Docker) before and after creating the candidate index, so the
recommendation is backed by real measurements rather than heuristics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from traceimpact.adapters import create_adapter
from traceimpact.analysis.statistics import pct_change
from traceimpact.benchmark.executor import ExecutorOptions, benchmark_query
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.orchestrator import expand_queries
from traceimpact.benchmark.seeding import apply_migrations, apply_seed
from traceimpact.benchmark.write_cost import (
    apply_heuristic_write_cost,
    estimate_storage_mb,
    summarise_write_cost,
)
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError, IsolationError
from traceimpact.models.index import IndexRecommendation
from traceimpact.models.query import Query


@dataclass
class QueryIndexTestResult:
    query_id: str
    query_name: Optional[str] = None
    p95_before_ms: float = 0.0
    p95_after_ms: float = 0.0
    latency_change_pct: Optional[float] = None
    execution_time_before_ms: Optional[float] = None
    execution_time_after_ms: Optional[float] = None
    execution_time_change_pct: Optional[float] = None
    total_cost_before: Optional[float] = None
    total_cost_after: Optional[float] = None
    buffer_reads_before: Optional[int] = None
    buffer_reads_after: Optional[int] = None
    plan_changed: bool = False
    error: Optional[str] = None


@dataclass
class IndexTestReport:
    recommendation: IndexRecommendation
    results: list[QueryIndexTestResult] = field(default_factory=list)
    applied: bool = False
    isolated: bool = True
    notes: list[str] = field(default_factory=list)


def test_index(
    config: Config,
    queries: list[Query],
    recommendation: IndexRecommendation,
    *,
    dsn_override: Optional[str] = None,
    iterations: Optional[int] = None,
    write_sql: Optional[str] = None,
    write_iterations: int = 5,
    allow_external: bool = False,
) -> IndexTestReport:
    """Test a candidate index in isolation and return measured before/after results."""
    base_dsn = config.database_url(dsn_override)
    if not base_dsn:
        raise IsolationError("No database URL configured.")
    mode = (config.isolation.mode or "none").lower()
    if mode == "none" and not allow_external:
        raise IsolationError(
            "Index testing needs an isolated database because it creates an index.",
            hint="Set isolation.mode to 'scratch' or 'docker', or pass --allow-external to test on the target database (the index is dropped afterwards).",
        )

    iters = iterations or config.benchmarks.iterations
    opts = ExecutorOptions(
        iterations=iters,
        warmup=config.benchmarks.warmup,
        concurrency=1,
        capture_plan=True,
        capture_buffers=True,
    )
    report = IndexTestReport(recommendation=recommendation)

    def make_adapter(dsn: str):
        return create_adapter(
            dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )

    def run(dsn: str, *, prepare: bool) -> None:
        adapter = make_adapter(dsn)
        try:
            adapter.connect()
            if prepare and config.benchmarks.migrations_dir:
                apply_migrations(adapter, config, log=report.notes)
            if prepare and (config.benchmarks.seed_script or config.benchmarks.seed_sql):
                apply_seed(adapter, config, log=report.notes)

            # Storage estimate (and, without --write-sql, heuristic write overhead)
            # from the live database being tested.
            try:
                rel = adapter.relation_stats(recommendation.table)
                existing_for_table = [
                    idx for idx in adapter.list_indexes(recommendation.table) if idx.table == recommendation.table
                ]
                if write_sql:
                    recommendation.storage_estimate_mb = estimate_storage_mb(
                        rel.total_size_bytes, rel.estimated_rows, len(recommendation.columns), recommendation.method
                    )
                else:
                    apply_heuristic_write_cost(
                        recommendation,
                        table_size_bytes=rel.total_size_bytes,
                        row_count=rel.estimated_rows,
                        existing_index_count=len(existing_for_table),
                    )
            except Exception:
                pass  # estimates are best-effort; measurements below still stand

            entries = expand_queries(queries)
            candidate_name = _index_name_from_sql(recommendation.sql)
            if candidate_name:
                existing_names = {idx.name.lower() for idx in adapter.list_indexes()}  # type: ignore[attr-defined]
                if candidate_name.lower() in existing_names:
                    raise BenchmarkError(
                        f"Index '{candidate_name}' already exists in the benchmarked database.",
                        hint=(
                            "Pick another candidate, or use a configuration whose migrations reproduce "
                            "the pre-index schema (see benchmarks.migrations_include / migrations_exclude)."
                        ),
                    )

            before_metrics = {}
            for entry in entries:
                query = entry.query.model_copy(update={"id": entry.query_id, "name": entry.query_name})
                before_metrics[entry.query_id] = benchmark_query(
                    adapter, query, dict(entry.params), options=opts
                )

            # Empirical write cost is measured transactionally (rolled back).
            if write_sql:
                try:
                    before_w, after_w = adapter.measure_write_cost(  # type: ignore[attr-defined]
                        write_sql, recommendation.sql, iterations=write_iterations
                    )
                    recommendation.write_cost_before_ms = round(before_w, 3)
                    recommendation.write_cost_after_ms = round(after_w, 3)
                    overhead, notes = summarise_write_cost(before_w, after_w)
                    recommendation.write_overhead_pct = overhead
                    recommendation.tradeoffs.extend(notes)
                except Exception as exc:
                    report.notes.append(f"Write-cost measurement failed: {exc}")

            created = False
            try:
                adapter.execute(recommendation.sql)
                created = True
                report.applied = True
                for entry in entries:
                    query = entry.query.model_copy(update={"id": entry.query_id, "name": entry.query_name})
                    after = benchmark_query(adapter, query, dict(entry.params), options=opts)
                    before = before_metrics[entry.query_id]
                    result = QueryIndexTestResult(
                        query_id=entry.query_id,
                        query_name=entry.query_name,
                        p95_before_ms=round(before.stats.p95_ms, 4),
                        p95_after_ms=round(after.stats.p95_ms, 4),
                        execution_time_before_ms=before.execution_time_ms,
                        execution_time_after_ms=after.execution_time_ms,
                        total_cost_before=before.plan.root.total_cost if before.plan else None,
                        total_cost_after=after.plan.root.total_cost if after.plan else None,
                        buffer_reads_before=before.buffers.total_reads if before.buffers else None,
                        buffer_reads_after=after.buffers.total_reads if after.buffers else None,
                        plan_changed=bool(
                            before.plan
                            and after.plan
                            and before.plan.structure_signature() != after.plan.structure_signature()
                        ),
                        error=after.error or before.error,
                    )
                    if result.p95_before_ms > 0:
                        result.latency_change_pct = round(
                            pct_change(result.p95_before_ms, result.p95_after_ms), 2
                        )
                    if (
                        result.execution_time_before_ms is not None
                        and result.execution_time_after_ms is not None
                        and result.execution_time_before_ms > 0
                    ):
                        result.execution_time_change_pct = round(
                            pct_change(result.execution_time_before_ms, result.execution_time_after_ms), 2
                        )
                    report.results.append(result)
            finally:
                if created and mode == "none":
                    # External target: always remove the test index again.
                    try:
                        index_name = _index_name_from_sql(recommendation.sql)
                        if index_name:
                            adapter.execute(f'DROP INDEX IF EXISTS "{index_name}"')
                    except Exception as exc:
                        report.notes.append(f"Failed to drop test index: {exc}")
        finally:
            adapter.close()

    if mode == "none":
        # Target database used as-is: never apply migrations or seed data here.
        run(base_dsn, prepare=False)
        report.isolated = False
    else:
        provider = create_isolation(config, base_dsn)
        with provider.session() as info:
            report.notes.append(f"Tested in isolated '{info.mode}' environment.")
            run(info.dsn, prepare=True)

    # Summarise measured benefit on the recommendation itself.
    valid = [r for r in report.results if r.latency_change_pct is not None and r.error is None]
    if valid:
        best = min(valid, key=lambda r: r.latency_change_pct or 0.0)
        if best.latency_change_pct is not None and best.latency_change_pct < 0:
            recommendation.estimated_read_improvement_pct = round(-best.latency_change_pct, 2)
            if best.latency_change_pct <= -20:
                recommendation.benefit = "high"
                recommendation.confidence = min(0.95, recommendation.confidence + 0.15)
            elif best.latency_change_pct <= -5:
                recommendation.benefit = "medium"
            recommendation.tradeoffs.append(
                f"Measured p95 latency change for '{best.query_id}': {best.latency_change_pct:+.1f}%."
            )
        elif all((r.latency_change_pct or 0) >= 0 for r in valid):
            recommendation.benefit = "low"
            recommendation.confidence = max(0.1, recommendation.confidence - 0.2)
            recommendation.tradeoffs.append("No latency improvement was measured for the tested queries.")
    return report


def _index_name_from_sql(sql: str) -> Optional[str]:
    import re

    match = re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", sql, re.IGNORECASE)
    return match.group(1) if match else None
