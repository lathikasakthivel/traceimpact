"""``traceimpact index`` command group: recommendations and isolated testing."""

from __future__ import annotations

from typing import Optional

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.adapters import create_adapter
from traceimpact.benchmark.executor import ExecutorOptions
from traceimpact.benchmark.index_test import IndexTestReport, test_index
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.orchestrator import (
    expand_queries,
    run_benchmark,
    run_benchmark_on_adapter,
)
from traceimpact.benchmark.seeding import apply_migrations, apply_seed
from traceimpact.cli.helpers import (
    build_report,
    console,
    emit_report,
    index_report_for_run,
    open_store,
    print_json,
    resolve_queries,
)
from traceimpact.config import Config, load_config
from traceimpact.errors import BenchmarkError, ConfigurationError
from traceimpact.models.index import IndexRecommendation, IndexReport
from traceimpact.models.query import Query
from traceimpact.sql.index_ddl import parse_index_ddl


def _fast_options(config: Config) -> ExecutorOptions:
    return ExecutorOptions(
        iterations=1,
        warmup=0,
        concurrency=1,
        capture_plan=True,
        capture_buffers=True,
        trim_outliers=False,
    )


def _live_adapter(config: Config, db_override: Optional[str]):
    dsn = config.database_url(db_override)
    if not dsn:
        return None
    adapter = create_adapter(
        dsn,
        adapter=config.database.adapter,
        connect_timeout=config.database.connect_timeout,
        statement_timeout_ms=config.database.statement_timeout_ms,
    )
    try:
        adapter.connect()
    except Exception:
        adapter.close()
        raise
    return adapter


def _compute_index_report(
    config: Config,
    *,
    db_override: Optional[str],
    queries: tuple[str, ...],
    run_id: Optional[str],
    use_hypopg: bool,
    store,
) -> tuple[IndexReport, list[Query]]:
    """Build an index report from a stored run or a fast plan-capture run.

    The plan capture (and, when available, HypoPG verification) runs inside the
    configured isolation environment so migrations, seed data and existing
    indexes match what benchmarks actually execute against. With
    ``isolation.mode: none`` the configured database is used read-only.
    """
    query_list = resolve_queries(config, queries or None) if (queries or run_id is None) else []
    mode = (config.isolation.mode or "none").lower()

    if run_id:
        run = store.get_run(run_id)
        if run is None:
            raise BenchmarkError(f"Run '{run_id}' not found.")
        if not query_list:
            query_list = resolve_queries(config, None)
        # A stored run's plans/indexes come from its own database context; only
        # use a live adapter (for HypoPG) when the target database is that same
        # non-isolated database.
        adapter = _live_adapter(config, db_override) if (use_hypopg and mode == "none") else None
        try:
            report = index_report_for_run(
                run,
                query_list,
                config,
                adapter=adapter,
                use_hypopg=use_hypopg and adapter is not None,
            )
        finally:
            if adapter is not None:
                adapter.close()
        return report, query_list

    if not query_list:
        raise ConfigurationError("No queries found for index analysis.")
    options = _fast_options(config)

    if mode == "none":
        runs = run_benchmark(
            config,
            query_list,
            dsn_override=db_override,
            use_isolation=False,  # read-only plan capture + hypothetical indexes only
            options=options,
            kind="index",
            apply_seed_data=False,
            migrations=False,
        )
        run = runs[0]
        store.save_run(run)
        adapter = _live_adapter(config, db_override) if use_hypopg else None
        try:
            report = index_report_for_run(run, query_list, config, adapter=adapter, use_hypopg=use_hypopg)
        finally:
            if adapter is not None:
                adapter.close()
        return report, query_list

    base_dsn = config.database_url(db_override)
    if not base_dsn:
        raise ConfigurationError(
            "No database URL configured.",
            hint="Pass --db or set TRACEIMPACT_DATABASE_URL / database.url.",
        )
    provider = create_isolation(config, base_dsn)
    with provider.session() as info:
        adapter = create_adapter(
            info.dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )
        ensure_error: Optional[str] = None
        try:
            adapter.connect()
            if config.benchmarks.migrations_dir:
                apply_migrations(adapter, config)
            if config.benchmarks.seed_script or config.benchmarks.seed_sql:
                apply_seed(adapter, config)
            if use_hypopg:
                # Isolated scratch/docker databases are throw-away; enabling the
                # extension here is safe and never happens on a user database.
                try:
                    adapter.ensure_hypopg(allow_create=True)
                except Exception as exc:
                    ensure_error = str(exc).splitlines()[0]
            run = run_benchmark_on_adapter(
                adapter,
                expand_queries(query_list, sweep=config.benchmarks.parameter_sweep),
                config,
                options=options,
                kind="index",
                metadata={"isolation": info.mode},
            )
            store.save_run(run)
            report = index_report_for_run(
                run,
                query_list,
                config,
                adapter=adapter if use_hypopg else None,
                use_hypopg=use_hypopg,
            )
            if ensure_error:
                report.notes.append(f"Could not enable HypoPG in the isolated database: {ensure_error}")
        finally:
            adapter.close()
    return report, query_list


@click.group("index")
def index_group() -> None:
    """Index intelligence: recommendations, redundancy detection and isolated testing."""


@index_group.command("recommend")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--run", "run_id", default=None, help="Use a stored benchmark run instead of capturing fresh plans.")
@click.option("--hypopg/--no-hypopg", default=True, help="Verify candidates with HypoPG when installed.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown", "html"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None)
def index_recommend_cmd(config_path, db_override, queries, run_id, hypopg, fmt, output) -> None:
    """Recommend missing indexes and flag redundant ones."""
    config = load_config(config_path)
    with open_store(config) as store:
        report, query_list = _compute_index_report(
            config,
            db_override=db_override,
            queries=queries,
            run_id=run_id,
            use_hypopg=hypopg,
            store=store,
        )
    if fmt == "terminal":
        _print_index_report(report)
        return
    # For non-terminal formats, wrap in the standard analysis report.
    wrapped = build_report(config=config, title=f"TraceImpact Index Recommendations — {config.project}", kind="index", index_report=report)
    emit_report(wrapped, fmt=fmt, output=output)


def _print_index_report(report: IndexReport) -> None:
    if report.recommendations:
        table = Table(title="Recommended indexes", header_style="bold")
        table.add_column("#", justify="right")
        table.add_column("Benefit")
        table.add_column("Conf.", justify="right")
        table.add_column("DDL")
        table.add_column("Read benefit", justify="right")
        table.add_column("Write cost", justify="right")
        table.add_column("Reason", overflow="fold")
        for i, rec in enumerate(report.recommendations, start=1):
            read_benefit = (
                f"{rec.estimated_read_improvement_pct:+.1f}%"
                if rec.estimated_read_improvement_pct is not None
                else ("tested" if rec.hypothetical_tested else "—")
            )
            write_cost = f"{rec.write_overhead_pct:+.1f}%" if rec.write_overhead_pct is not None else "—"
            table.add_row(str(i), rec.benefit, f"{rec.confidence:.2f}", rec.sql, read_benefit, write_cost, rec.reason)
        console.print(table)
        for i, rec in enumerate(report.recommendations, start=1):
            extra = []
            if rec.hypothetical_tested and rec.read_cost_before is not None and rec.read_cost_after is not None:
                extra.append(f"HypoPG cost {rec.read_cost_before:.1f} → {rec.read_cost_after:.1f}")
            if rec.storage_estimate_mb is not None:
                extra.append(f"~{rec.storage_estimate_mb:.2f} MB")
            if rec.related_queries:
                extra.append("queries: " + ", ".join(rec.related_queries))
            if extra:
                console.print(f"  [dim]#{i}: " + " · ".join(extra) + "[/dim]")
        console.print("\nTest a candidate in isolation: [bold]traceimpact index test --index 1[/bold]")
    else:
        console.print("[green]No missing index candidates were identified.[/green]")
    if report.redundant_indexes:
        table = Table(title="Redundant indexes", header_style="bold")
        table.add_column("Redundant")
        table.add_column("Table")
        table.add_column("Covered by")
        table.add_column("Reason", overflow="fold")
        for r in report.redundant_indexes:
            table.add_row(r.redundant, r.table, r.covered_by, r.reason)
        console.print(table)
    for note in report.notes:
        console.print(f"[dim]• {escape(note)}[/dim]")


def recommendation_from_ddl(ddl: str) -> IndexRecommendation:
    """Build a minimal recommendation from a user-supplied CREATE INDEX statement."""
    try:
        parsed = parse_index_ddl(ddl)
    except ValueError as exc:
        raise BenchmarkError(
            f"Could not parse the --ddl statement: {exc}",
            hint="Expected a single CREATE INDEX <name> ON <table> (<columns/expressions>) [WHERE ...];",
        ) from None
    return IndexRecommendation(
        table=parsed.table or "",
        columns=parsed.columns,
        method=parsed.method,
        expressions=parsed.expressions,
        predicate=parsed.predicate,
        reason="User-supplied candidate index",
        benefit="medium",
        confidence=0.5,
        sql=parsed.ddl + ";",
        tradeoffs=[],
    )


@index_group.command("test")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--run", "run_id", default=None, help="Use a stored run's plans to select the candidate.")
@click.option("--index", "index_number", type=int, default=None, help="1-based recommendation number from 'index recommend' (default: 1).")
@click.option("--ddl", default=None, help="Test a custom CREATE INDEX statement instead of a recommendation.")
@click.option("--query-id", "query_ids", multiple=True, help="Restrict testing to these query ids.")
@click.option("--iterations", type=int, default=None, help="Measured iterations before/after.")
@click.option("--write-sql", default=None, help="Write statement (INSERT/UPDATE/DELETE) used to measure write overhead.")
@click.option("--write-iterations", type=int, default=5, show_default=True)
@click.option("--allow-external", is_flag=True, help="Allow testing on the target database (index is dropped afterwards).")
@click.option("--json", "as_json", is_flag=True, help="Print JSON results.")
def index_test_cmd(
    config_path,
    db_override,
    queries,
    run_id,
    index_number,
    ddl,
    query_ids,
    iterations,
    write_sql,
    write_iterations,
    allow_external,
    as_json,
) -> None:
    """Measure a candidate index's read benefit and write overhead in isolation."""
    config = load_config(config_path)
    query_list = resolve_queries(config, queries or None)

    with open_store(config) as store:
        if ddl:
            recommendation = recommendation_from_ddl(ddl)
        else:
            report, query_list = _compute_index_report(
                config,
                db_override=db_override,
                queries=queries,
                run_id=run_id,
                use_hypopg=False,
                store=store,
            )
            if not report.recommendations:
                raise BenchmarkError(
                    "No index recommendations available to test.",
                    hint="Pass --ddl 'CREATE INDEX ...' to test a custom index.",
                )
            number = index_number or 1
            if number < 1 or number > len(report.recommendations):
                raise BenchmarkError(f"--index must be between 1 and {len(report.recommendations)}.")
            recommendation = report.recommendations[number - 1]

    # Choose the queries to measure.
    if query_ids:
        selected = [q for q in query_list if q.id in set(query_ids)]
        if not selected:
            raise BenchmarkError(f"No queries matched --query-id {', '.join(query_ids)}.")
    else:
        related = set(recommendation.related_queries)
        selected = [q for q in query_list if q.id in related] or query_list

    result = test_index(
        config,
        selected,
        recommendation,
        dsn_override=db_override,
        iterations=iterations,
        write_sql=write_sql,
        write_iterations=write_iterations,
        allow_external=allow_external,
    )

    if as_json:
        print_json(result.__dict__ | {"recommendation": recommendation.model_dump(mode="json")})
        return
    _print_test_report(result)


def _print_test_report(result: IndexTestReport) -> None:
    rec = result.recommendation
    console.print(f"[bold]Candidate:[/bold] {escape(rec.sql)}")
    table = Table(title="Index test results (before → after)", header_style="bold")
    table.add_column("Query")
    table.add_column("p95 before", justify="right")
    table.add_column("p95 after", justify="right")
    table.add_column("Δ p95", justify="right")
    table.add_column("Exec time before", justify="right")
    table.add_column("Exec time after", justify="right")
    table.add_column("Δ exec", justify="right")
    table.add_column("Cost before → after")
    table.add_column("Buffers before → after")
    table.add_column("Plan")
    for r in result.results:
        lat = f"{r.latency_change_pct:+.1f}%" if r.latency_change_pct is not None else "—"
        ex = f"{r.execution_time_change_pct:+.1f}%" if r.execution_time_change_pct is not None else "—"
        cost = (
            f"{r.total_cost_before:.0f} → {r.total_cost_after:.0f}"
            if r.total_cost_before is not None and r.total_cost_after is not None
            else "—"
        )
        bufs = (
            f"{r.buffer_reads_before:,} → {r.buffer_reads_after:,}"
            if r.buffer_reads_before is not None and r.buffer_reads_after is not None
            else "—"
        )
        table.add_row(
            r.query_name or r.query_id,
            f"{r.p95_before_ms:.2f} ms",
            f"{r.p95_after_ms:.2f} ms",
            lat,
            f"{r.execution_time_before_ms:.2f} ms" if r.execution_time_before_ms is not None else "—",
            f"{r.execution_time_after_ms:.2f} ms" if r.execution_time_after_ms is not None else "—",
            ex,
            cost,
            bufs,
            "changed" if r.plan_changed else "same",
        )
    console.print(table)
    console.print(
        f"[bold]Verdict:[/bold] benefit={rec.benefit} confidence={rec.confidence:.2f}"
        + (f" read improvement={rec.estimated_read_improvement_pct:+.1f}%" if rec.estimated_read_improvement_pct is not None else "")
    )
    if rec.write_cost_before_ms is not None and rec.write_cost_after_ms is not None:
        console.print(
            f"[bold]Write cost:[/bold] {rec.write_cost_before_ms:.2f} ms → {rec.write_cost_after_ms:.2f} ms"
            + (f" ({rec.write_overhead_pct:+.1f}%)" if rec.write_overhead_pct is not None else "")
        )
    for note in rec.tradeoffs:
        console.print(f"  [dim]• {escape(note)}[/dim]")
    for note in result.notes:
        console.print(f"[dim]• {escape(note)}[/dim]")
    if not result.isolated:
        console.print("[yellow]Note: tested on the target database; the index was dropped afterwards.[/yellow]")
