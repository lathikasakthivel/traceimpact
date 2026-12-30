"""``traceimpact baseline`` command group: manage versioned performance baselines."""

from __future__ import annotations

import json
from pathlib import Path

import click
from rich.panel import Panel
from rich.table import Table

from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import (
    console,
    make_executor_options,
    open_store,
    parse_dataset_sizes,
    print_json,
    resolve_queries,
)
from traceimpact.config import load_config
from traceimpact.errors import StorageError


@click.group("baseline")
def baseline_group() -> None:
    """List, save, inspect, export and import performance baselines."""


@baseline_group.command("list")
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to traceimpact.yml.")
@click.option("--label", default=None, help="Only baselines tagged with this label.")
@click.option("--fingerprint", default=None, help="Only baselines for this query fingerprint.")
@click.option("--environment", default=None, help="Only baselines for this environment.")
@click.option("--limit", type=int, default=100, show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Print JSON instead of a table.")
def baseline_list(config_path, label, fingerprint, environment, limit, as_json) -> None:
    """List stored baselines."""
    config = load_config(config_path)
    with open_store(config) as store:
        items = store.list_baselines(label=label, query_fingerprint=fingerprint, environment=environment, limit=limit)
        if as_json:
            print_json([item.model_dump(mode="json") for item in items])
            return
        if not items:
            console.print("[yellow]No baselines found.[/yellow]")
            console.print("Save one with: [bold]traceimpact benchmark --label main[/bold]")
            return
        table = Table(title="TraceImpact baselines", header_style="bold")
        table.add_column("ID")
        table.add_column("Label")
        table.add_column("Query")
        table.add_column("Environment")
        table.add_column("p95", justify="right")
        table.add_column("Branch")
        table.add_column("Commit")
        table.add_column("Created")
        for item in items:
            table.add_row(
                item.id,
                item.label or "—",
                item.query_name or "—",
                item.environment,
                f"{item.p95_ms:.2f} ms",
                item.git_branch or "—",
                (item.git_commit or "—")[:8],
                item.created_at.strftime("%Y-%m-%d %H:%M"),
            )
        console.print(table)


@baseline_group.command("save")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--label", default=None, help="Label to bind to the saved baselines (e.g. main).")
@click.option("--run", "run_id", default=None, help="Save baselines from a stored benchmark run id.")
@click.option("--queries", multiple=True, type=click.Path(), help="Query files/globs (runs a fresh benchmark).")
@click.option("--db", "db_override", default=None, help="Database URL override.")
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=None)
@click.option("--dataset-sizes", multiple=True, type=int)
@click.option("--no-isolation", is_flag=True, help="Benchmark the target database directly.")
@click.option("--no-replace-label", is_flag=True, help="Keep existing baselines bound to the label.")
def baseline_save(
    config_path,
    label,
    run_id,
    queries,
    db_override,
    iterations,
    warmup,
    concurrency,
    dataset_sizes,
    no_isolation,
    no_replace_label,
) -> None:
    """Save baselines from a stored run or by running a fresh benchmark."""
    config = load_config(config_path)
    with open_store(config) as store:
        if run_id:
            run = store.get_run(run_id)
            if run is None:
                raise StorageError(f"Run '{run_id}' not found.", hint="Run 'traceimpact report --run latest' or check the run id.")
            saved = store.save_run_as_baselines(run, label=label, replace_label=not no_replace_label)
            _report_saved(saved, label)
            return

        query_list = resolve_queries(config, queries or None)
        options = make_executor_options(
            config, iterations=iterations, warmup=warmup, concurrency=concurrency
        )
        runs = run_benchmark(
            config,
            query_list,
            dsn_override=db_override,
            use_isolation=False if no_isolation else None,
            dataset_sizes=parse_dataset_sizes(dataset_sizes),
            options=options,
            kind="baseline",
        )
        all_saved = []
        for run in runs:
            store.save_run(run)
            all_saved.extend(
                store.save_run_as_baselines(run, label=label, replace_label=not no_replace_label)
            )
        _report_saved(all_saved, label)


def _report_saved(saved, label) -> None:
    if not saved:
        console.print("[yellow]No successful queries to save as baselines.[/yellow]")
        return
    table = Table(title="Saved baselines" + (f" → label '{label}'" if label else ""), header_style="bold")
    table.add_column("Baseline ID")
    table.add_column("Query")
    table.add_column("p95", justify="right")
    table.add_column("Plan fingerprint")
    for b in saved:
        table.add_row(b.id, b.query_name or b.query_id, f"{b.stats.p95_ms:.2f} ms", b.plan_fingerprint or "—")
    console.print(table)


@baseline_group.command("show")
@click.argument("baseline_id")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--json", "as_json", is_flag=True)
def baseline_show(baseline_id, config_path, as_json) -> None:
    """Show one baseline in detail."""
    config = load_config(config_path)
    with open_store(config) as store:
        baseline = store.get_baseline(baseline_id)
        if baseline is None:
            raise StorageError(f"Baseline '{baseline_id}' not found.")
        if as_json:
            print_json(baseline.model_dump(mode="json"))
            return
        lines = [
            f"[bold]Query:[/bold] {baseline.query_name or baseline.query_id}",
            f"[bold]Label:[/bold] {baseline.label or '—'}",
            f"[bold]Fingerprint:[/bold] {baseline.query_fingerprint}",
            f"[bold]Plan fingerprint:[/bold] {baseline.plan_fingerprint or '—'}",
            f"[bold]Environment:[/bold] {baseline.environment}",
            f"[bold]Commit:[/bold] {baseline.git_commit or '—'} ({baseline.git_branch or '—'})",
            f"[bold]Schema version:[/bold] {baseline.schema_version or '—'}",
            f"[bold]Dataset size:[/bold] {baseline.dataset_size if baseline.dataset_size is not None else '—'}",
            f"[bold]Latency:[/bold] p50 {baseline.stats.p50_ms:.2f} ms · p95 {baseline.stats.p95_ms:.2f} ms · p99 {baseline.stats.p99_ms:.2f} ms ({baseline.stats.count} samples)",
            f"[bold]Execution time:[/bold] {baseline.execution_time_ms if baseline.execution_time_ms is not None else '—'} ms",
            f"[bold]Buffers:[/bold] {baseline.buffers.total_reads if baseline.buffers else '—'} reads / {baseline.buffers.total_hits if baseline.buffers else '—'} hits",
            "",
            "[bold]SQL:[/bold]",
            baseline.sql,
        ]
        console.print(Panel("\n".join(lines), title=f"Baseline {baseline.id}", border_style="blue"))
        if baseline.plan is not None:
            console.print(f"[dim]Plan: {baseline.plan.plan_fingerprint()} — {baseline.plan.root.node_type} (cost {baseline.plan.root.total_cost:.2f})[/dim]")


@baseline_group.command("delete")
@click.argument("baseline_id", required=False)
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--label", default=None, help="Delete a label binding instead of a baseline id.")
def baseline_delete(baseline_id, config_path, label) -> None:
    """Delete a baseline by id, or remove a label binding with --label."""
    config = load_config(config_path)
    if not baseline_id and not label:
        raise click.UsageError("Provide a BASELINE_ID or --label.")
    with open_store(config) as store:
        if label:
            removed = store.delete_label(label)
            console.print(f"[green]Removed label '{label}'[/green] ({removed} binding(s)); baselines were kept.")
        else:
            deleted = store.delete_baseline(baseline_id)
            if deleted:
                console.print(f"[green]Deleted baseline {baseline_id}[/green]")
            else:
                raise StorageError(f"Baseline '{baseline_id}' not found.")


@baseline_group.command("export")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--label", default=None, help="Export only baselines bound to this label.")
@click.option("--output", "-o", default=None, help="Output JSON file (default: stdout).")
def baseline_export(config_path, label, output) -> None:
    """Export baselines as portable JSON."""
    config = load_config(config_path)
    with open_store(config) as store:
        data = store.export_baselines(label=label)
    text = json.dumps(data, indent=2)
    if output:
        Path(output).write_text(text, encoding="utf-8")
        console.print(f"[green]Exported {len(data)} baseline(s) to[/green] {output}")
    else:
        print(text)


@baseline_group.command("import")
@click.argument("source", type=click.Path(exists=True, dir_okay=False))
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--label", default=None, help="Bind imported baselines to this label.")
@click.option("--replace-label", is_flag=True, help="Replace existing bindings for the label.")
def baseline_import(source, config_path, label, replace_label) -> None:
    """Import baselines from a JSON export."""
    config = load_config(config_path)
    try:
        data = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StorageError(f"Could not read import file {source}: {exc}") from exc
    if isinstance(data, dict) and "baselines" in data:
        data = data["baselines"]
    if not isinstance(data, list):
        raise StorageError("Import file must contain a JSON array of baselines.")
    with open_store(config) as store:
        count = store.import_baselines(data, label=label, replace_label=replace_label)
    console.print(f"[green]Imported {count} baseline(s)[/green]" + (f" under label '{label}'" if label else ""))
