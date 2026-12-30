"""``traceimpact workload`` command group: profile real traffic and replay it."""

from __future__ import annotations

from pathlib import Path

import click
from rich.table import Table

from traceimpact.adapters import create_adapter
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.seeding import apply_migrations, apply_seed
from traceimpact.benchmark.workload import profile_workload, replay_workload, replayable_entries
from traceimpact.cli.helpers import console, print_json
from traceimpact.config import load_config
from traceimpact.errors import BenchmarkError, ConfigurationError
from traceimpact.models.workload import WorkloadProfile


def _make_adapter(config, dsn: str):
    return create_adapter(
        dsn,
        adapter=config.database.adapter,
        connect_timeout=config.database.connect_timeout,
        statement_timeout_ms=config.database.statement_timeout_ms,
    )


@click.group("workload")
def workload_group() -> None:
    """Profile query traffic with pg_stat_statements and replay workloads."""


@workload_group.command("profile")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--limit", type=int, default=50, show_default=True)
@click.option("--min-calls", type=int, default=1, show_default=True)
@click.option("--environment", default=None, help="Environment label stored in the profile.")
@click.option("--output", "-o", default=None, help="Write the workload profile as JSON.")
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of a table.")
def workload_profile(config_path, db_override, limit, min_calls, environment, output, as_json) -> None:
    """Capture the top queries from pg_stat_statements."""
    config = load_config(config_path)
    dsn = config.database_url(db_override)
    if not dsn:
        raise ConfigurationError("No database URL configured.")
    adapter = _make_adapter(config, dsn)
    adapter.connect()
    try:
        profile = profile_workload(
            adapter,
            limit=limit,
            min_calls=min_calls,
            environment=environment or config.project,
        )
    finally:
        adapter.close()

    if output:
        Path(output).write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    if as_json:
        print_json(profile.model_dump(mode="json"))
        return

    table = Table(title="Workload profile (pg_stat_statements)", header_style="bold")
    table.add_column("Time %", justify="right")
    table.add_column("Calls", justify="right")
    table.add_column("Total ms", justify="right")
    table.add_column("Mean ms", justify="right")
    table.add_column("Buf %", justify="right")
    table.add_column("Query", overflow="fold")
    for entry in profile.entries:
        snippet = " ".join(entry.query.split())
        if len(snippet) > 110:
            snippet = snippet[:107] + "..."
        table.add_row(
            f"{entry.total_time_share:.1f}%",
            f"{entry.calls:,}",
            f"{entry.total_exec_time_ms:,.1f}",
            f"{entry.mean_exec_time_ms:.2f}",
            f"{entry.buffer_share:.1f}%",
            snippet,
        )
    console.print(table)
    console.print(
        f"[dim]{len(profile.entries)} statement(s) · {profile.total_calls:,} calls · "
        f"{profile.total_exec_time_ms:,.1f} ms total exec time[/dim]"
    )
    if output:
        console.print(f"[green]Workload profile written to[/green] {output}")


@workload_group.command("replay")
@click.argument("profile_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--concurrency", type=int, default=4, show_default=True)
@click.option("--iterations", type=int, default=1, show_default=True, help="Passes over the workload per worker.")
@click.option("--duration", type=float, default=None, help="Run for N seconds instead of a fixed iteration count.")
@click.option("--no-isolation", is_flag=True, help="Replay against the configured database directly.")
@click.option("--json", "as_json", is_flag=True)
def workload_replay(profile_file, config_path, db_override, concurrency, iterations, duration, no_isolation, as_json) -> None:
    """Replay a captured workload profile with concurrency."""
    config = load_config(config_path)
    dsn = config.database_url(db_override)
    if not dsn:
        raise ConfigurationError("No database URL configured.")
    try:
        profile = WorkloadProfile.model_validate_json(Path(profile_file).read_text(encoding="utf-8"))
    except Exception as exc:
        raise BenchmarkError(f"Could not load workload profile {profile_file}: {exc}") from exc

    entries = replayable_entries(profile.entries)
    if not entries:
        raise BenchmarkError(
            "The workload profile contains no replayable statements.",
            hint="Statements with bind parameters ($1, ...) or COPY/VACUUM cannot be replayed without parameter values.",
        )

    mode = (config.isolation.mode or "none").lower()
    should_isolate = (not no_isolation) and mode != "none"

    def run_against(run_dsn: str) -> None:
        result = replay_workload(
            lambda: _make_adapter(config, run_dsn),
            entries,
            concurrency=concurrency,
            iterations=iterations,
            duration_s=duration,
        )
        if as_json:
            print_json(result.model_dump(mode="json"))
            return
        table = Table(title="Workload replay", header_style="bold")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Statements replayed", f"{result.workload_size}")
        table.add_row("Concurrency", f"{result.concurrency}")
        table.add_row("Samples", f"{len(result.latencies_ms):,}")
        table.add_row("Duration", f"{result.duration_ms:,.1f} ms")
        table.add_row("Throughput", f"{result.throughput_qps:,.1f} qps")
        table.add_row("p50 latency", f"{result.p50_ms:.2f} ms")
        table.add_row("p95 latency", f"{result.p95_ms:.2f} ms")
        table.add_row("p99 latency", f"{result.p99_ms:.2f} ms")
        table.add_row("Errors", f"{result.errors}")
        console.print(table)

    if should_isolate:
        provider = create_isolation(config, dsn)
        with provider.session() as info:
            setup = _make_adapter(config, info.dsn)
            setup.connect()
            try:
                if config.benchmarks.migrations_dir:
                    apply_migrations(setup, config)
                if config.benchmarks.seed_script or config.benchmarks.seed_sql:
                    apply_seed(setup, config)
            finally:
                setup.close()
            console.print(f"[dim]Replaying in isolated '{info.mode}' environment[/dim]")
            run_against(info.dsn)
    else:
        run_against(dsn)
