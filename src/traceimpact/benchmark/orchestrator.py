"""Benchmark orchestration: queries → isolated execution → BenchmarkRun."""

from __future__ import annotations

import platform
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from traceimpact.adapters import create_adapter
from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.benchmark.executor import ExecutorOptions, benchmark_query
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.seeding import apply_migrations, apply_seed
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError, ConfigurationError
from traceimpact.git_utils import collect_git_info
from traceimpact.models.benchmark import BenchmarkRun, QueryMetrics
from traceimpact.models.query import Query


@dataclass
class QueryEntry:
    """One benchmarkable unit: a query plus one parameter combination."""

    query: Query
    params: dict[str, Any]
    query_id: str
    query_name: Optional[str]


def expand_queries(queries: list[Query], *, sweep: bool = True) -> list[QueryEntry]:
    """Expand queries into (query, params) entries, one per parameter set.

    With ``sweep=False`` only the first parameter combination of each query is
    measured (``benchmarks.parameter_sweep: false``).
    """
    entries: list[QueryEntry] = []
    for query in queries:
        combos = query.param_combinations()
        if not sweep:
            combos = combos[:1]
        multiple = len(combos) > 1
        for index, params in enumerate(combos):
            if multiple:
                qid = f"{query.id}#{index + 1}"
                name = f"{query.name or query.id} #{index + 1}"
            else:
                qid = query.id
                name = query.name
            entries.append(QueryEntry(query=query, params=dict(params), query_id=qid, query_name=name))
    return entries


def _metrics_for_entry(
    entry: QueryEntry,
    metrics: QueryMetrics,
) -> QueryMetrics:
    """Apply the expanded query id/name and a copy of the base query."""
    metrics.query_id = entry.query_id
    metrics.query_name = entry.query_name
    return metrics


def collect_environment_metadata(
    adapter: DatabaseAdapter,
    config: Config,
    options: ExecutorOptions,
    *,
    dataset_size: Optional[int] = None,
) -> dict[str, Any]:
    """Capture environment metadata used to judge benchmark comparability.

    Everything is best-effort: failures are recorded rather than raised, so
    non-PostgreSQL/experimental adapters still work.
    """
    env: dict[str, Any] = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "python_version": sys.version.split()[0],
        "adapter": getattr(adapter, "name", "unknown"),
        "dialect": getattr(adapter, "dialect", "unknown"),
        "profile": options.profile,
        "cache_mode": options.cache_mode,
        "iterations": options.iterations,
        "warmup": options.warmup,
        "concurrency": options.concurrency,
        "dataset_size": dataset_size,
        "project": config.project,
    }
    try:
        env["server_version"] = str(adapter.server_version())
    except Exception as exc:
        env["server_version_error"] = str(exc)
    try:
        rows = adapter.execute(
            "SELECT current_database(), current_setting('server_version'), "
            "current_setting('shared_buffers'), current_setting('work_mem'), "
            "current_setting('effective_cache_size'), current_setting('random_page_cost'), "
            "current_setting('max_connections'), current_setting('jit')"
        )
        if rows:
            row = rows[0]
            env["database"] = row[0]
            env["postgres_version"] = str(row[1])
            env["settings"] = {
                "shared_buffers": str(row[2]),
                "work_mem": str(row[3]),
                "effective_cache_size": str(row[4]),
                "random_page_cost": str(row[5]),
                "max_connections": str(row[6]),
                "jit": str(row[7]),
            }
    except Exception as exc:
        env["settings_error"] = str(exc)
    return env


def collect_database_context(adapter: DatabaseAdapter) -> dict[str, Any]:
    """Collect relation statistics and existing indexes for diagnostics/index advice."""
    context: dict[str, Any] = {"relation_stats": {}, "existing_indexes": []}
    try:
        tables = adapter.list_tables()  # type: ignore[attr-defined]
    except Exception:
        tables = []
    for table in tables:
        try:
            stats = adapter.relation_stats(table)
            context["relation_stats"][table] = {
                "estimated_rows": stats.estimated_rows,
                "relation_pages": stats.relation_pages,
                "total_size_bytes": stats.total_size_bytes,
            }
        except Exception:
            continue
    try:
        context["existing_indexes"] = [idx.model_dump() for idx in adapter.list_indexes()]
    except Exception:
        context["existing_indexes"] = []
    return context


def run_benchmark_on_adapter(
    adapter: DatabaseAdapter,
    entries: list[QueryEntry],
    config: Config,
    *,
    adapter_factory: Optional[Callable[[], DatabaseAdapter]] = None,
    options: Optional[ExecutorOptions] = None,
    kind: str = "benchmark",
    environment: Optional[str] = None,
    dataset_size: Optional[int] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> BenchmarkRun:
    """Run all entries against an already-connected adapter."""
    opts = options or ExecutorOptions(
        iterations=config.benchmarks.iterations,
        warmup=config.benchmarks.warmup,
        concurrency=config.benchmarks.concurrency,
        timeout_ms=config.benchmarks.timeout_ms,
        profile=config.benchmarks.profile,
        cache_mode=config.benchmarks.cache_mode,
    )
    git = collect_git_info(config.project_root)
    started = time.perf_counter()
    results: list[QueryMetrics] = []
    context = collect_database_context(adapter)

    for entry in entries:
        # Each entry gets a fresh Query clone with the entry id so plan/source
        # metadata and errors are attributed correctly.
        query_copy = entry.query.model_copy(update={"id": entry.query_id, "name": entry.query_name})
        if not entry.params:
            params = dict(entry.params)
        else:
            params = dict(entry.params)
        try:
            metrics = benchmark_query(
                adapter,
                query_copy,
                params,
                options=opts,
                adapter_factory=adapter_factory,
            )
        except Exception as exc:  # defensive: never abort the whole run
            metrics = QueryMetrics(
                query_id=entry.query_id,
                query_fingerprint=entry.query.fingerprint,
                query_name=entry.query_name,
                sql=entry.query.sql,
                normalized_sql=entry.query.normalized_sql,
                params=dict(entry.params),
                error=str(exc),
            )
        results.append(metrics)

    duration_ms = (time.perf_counter() - started) * 1000.0
    run_metadata: dict[str, Any] = dict(metadata or {})
    run_metadata["database_context"] = context
    run_metadata["environment"] = collect_environment_metadata(
        adapter, config, opts, dataset_size=dataset_size
    )
    run_metadata["benchmark_policy"] = {
        "profile": opts.profile,
        "cache_mode": opts.cache_mode,
        "iterations": opts.iterations,
        "warmup": opts.warmup,
        "concurrency": opts.concurrency,
        "trim_outliers": bool(opts.trim_outliers),
        "parameter_sweep": bool(config.benchmarks.parameter_sweep),
    }
    run = BenchmarkRun(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc),
        kind=kind,
        environment=environment or config.project,
        git_commit=git.commit,
        git_branch=git.branch,
        config_hash=config.config_hash(),
        dataset_size=dataset_size,
        concurrency=opts.concurrency,
        queries=results,
        duration_ms=round(duration_ms, 2),
        metadata=run_metadata,
    )
    return run


def run_benchmark(
    config: Config,
    queries: list[Query],
    *,
    dsn_override: Optional[str] = None,
    use_isolation: Optional[bool] = None,
    dataset_sizes: Optional[list[int]] = None,
    options: Optional[ExecutorOptions] = None,
    kind: str = "benchmark",
    environment: Optional[str] = None,
    apply_seed_data: bool = True,
    migrations: Optional[bool] = None,
    setup_target: Optional[bool] = None,
) -> list[BenchmarkRun]:
    """Run a full benchmark suite with optional isolation, migrations and seeding.

    Returns one :class:`BenchmarkRun` per dataset size (or a single run when no
    dataset sizes are configured).
    """
    base_dsn = config.database_url(dsn_override)
    if not base_dsn:
        raise ConfigurationError(
            "No database URL configured.",
            hint="Set database.url in traceimpact.yml, pass --db, or export TRACEIMPACT_DATABASE_URL.",
        )

    if not queries:
        raise BenchmarkError("No queries to benchmark.", hint="Add SQL files or pass --queries.")

    entries = expand_queries(queries, sweep=config.benchmarks.parameter_sweep)
    sizes: list[Optional[int]] = list(dataset_sizes) if dataset_sizes else list(config.benchmarks.dataset_sizes) or [None]

    mode = (config.isolation.mode or "none").lower()
    should_isolate = use_isolation if use_isolation is not None else (mode != "none")
    has_migrations = bool(config.benchmarks.migrations_dir)
    has_seed = bool(config.benchmarks.seed_script or config.benchmarks.seed_sql)
    if should_isolate:
        should_migrate = migrations if migrations is not None else has_migrations
        should_seed = apply_seed_data and has_seed
    else:
        # Never mutate the target database unless explicitly requested.
        prepare_target = setup_target if setup_target is not None else config.benchmarks.setup_target
        should_migrate = migrations if migrations is not None else (prepare_target and has_migrations)
        should_seed = apply_seed_data and prepare_target and has_seed

    def make_adapter(dsn: str) -> DatabaseAdapter:
        return create_adapter(
            dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )

    runs: list[BenchmarkRun] = []

    def execute_against(dsn: str, isolation_mode: str) -> None:
        log: list[str] = []
        setup_adapter = make_adapter(dsn)
        try:
            setup_adapter.connect()
            if should_migrate:
                apply_migrations(setup_adapter, config, log=log)
            for index, size in enumerate(sizes):
                if index > 0 and (should_migrate or should_seed):
                    # Reset the schema for each additional dataset size so the
                    # runs are independent and comparable.
                    setup_adapter.execute_script("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
                    if should_migrate:
                        apply_migrations(setup_adapter, config, log=log)
                if should_seed:
                    apply_seed(setup_adapter, config, dataset_size=size, log=log)

                opts = options or ExecutorOptions(
                    iterations=config.benchmarks.iterations,
                    warmup=config.benchmarks.warmup,
                    concurrency=config.benchmarks.concurrency,
                    timeout_ms=config.benchmarks.timeout_ms,
                    profile=config.benchmarks.profile,
                    cache_mode=config.benchmarks.cache_mode,
                )
                factory = (lambda d=dsn: make_adapter(d)) if opts.concurrency > 1 else None
                run = run_benchmark_on_adapter(
                    setup_adapter,
                    entries,
                    config,
                    adapter_factory=factory,
                    options=opts,
                    kind=kind,
                    environment=environment,
                    dataset_size=size,
                    metadata={
                        "isolation": isolation_mode,
                        "setup_log": log,
                        "queries_file_count": len(queries),
                    },
                )
                runs.append(run)
        finally:
            setup_adapter.close()

    if should_isolate:
        provider = create_isolation(config, base_dsn)
        with provider.session() as info:
            execute_against(info.dsn, info.mode)
    else:
        execute_against(base_dsn, "none")

    return runs
