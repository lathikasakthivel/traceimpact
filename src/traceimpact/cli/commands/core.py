"""Core CLI commands: init, analyze, benchmark, compare, gate, report, doctor, version."""

from __future__ import annotations

import json
import os
import platform
from pathlib import Path
from typing import Optional

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.adapters import create_adapter
from traceimpact.analysis.regression import compare_run
from traceimpact.benchmark.isolation import docker_available
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import (
    build_report,
    console,
    diagnostics_for_run,
    emit_report,
    exit_with_gate,
    fail_on_threshold,
    index_report_for_run,
    make_executor_options,
    open_store,
    parse_dataset_sizes,
    resolve_queries,
)
from traceimpact.config import Config, load_config
from traceimpact.discovery import (
    connection_failure_hint,
    discover_project,
    generate_config_yaml,
    mask_dsn,
    validate_database_url,
    write_discovered_queries,
)
from traceimpact.errors import ConfigurationError, TraceImpactError, StorageError
from traceimpact.git_utils import is_git_repo
from traceimpact.legacy import env_lookup
from traceimpact.reporting.renderers import to_json, write_report
from traceimpact.sql.query_files import resolve_query_globs
from traceimpact.version import __version__

_EXAMPLE_QUERY = """\
-- name: example_query
-- Example benchmark query. Replace with queries that matter to your application.
-- params: id=1
SELECT id, name
FROM example_table
WHERE id = :id;
"""


@click.command("init")
@click.option("--dir", "directory", type=click.Path(file_okay=False), default=".", show_default=True, help="Project directory.")
@click.option("--database-url", default=None, help="Database URL to write into traceimpact.yml.")
@click.option("--force", is_flag=True, help="Overwrite an existing traceimpact.yml.")
@click.option("--example/--no-example", default=True, help="Create an example query file when no queries are discovered.")
@click.option("--extract-queries/--no-extract-queries", default=True, help="Export SQL found in application code when no query files exist.")
@click.option("--check-db", is_flag=True, help="Probe the discovered PostgreSQL URL (read-only connection).")
def init_cmd(directory, database_url, force, example, extract_queries, check_db) -> None:
    """Create a tailored TraceImpact configuration by inspecting the project.

    Discovers frameworks/ORMs, query files, SQL embedded in application code,
    migrations, seed data and PostgreSQL URLs without executing application code
    or modifying any database.
    """
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    config_file = root / "traceimpact.yml"
    if config_file.exists() and not force:
        raise ConfigurationError(
            f"{config_file} already exists.",
            hint="Use --force to overwrite it.",
        )
    if database_url:
        database_url = validate_database_url(database_url, source="--database-url")
    discovery = discover_project(
        root,
        check_db=check_db,
        database_url=database_url,
        ignore_config_url=force and not database_url,
    )
    yaml_text = generate_config_yaml(discovery, project=discovery.project_name, database_url=database_url)
    config_file.write_text(yaml_text, encoding="utf-8")
    (root / ".traceimpact").mkdir(exist_ok=True)
    created = [config_file]
    exported_queries = False
    if not discovery.query_files:
        queries_dir = root / "queries"
        if extract_queries and discovery.embedded_queries:
            queries_dir.mkdir(exist_ok=True)
            target = queries_dir / "discovered.sql"
            if not target.exists():
                written = write_discovered_queries(discovery.embedded_queries, target, root=root)
                if written is not None:
                    created.append(written)
                    exported_queries = True
        elif example:
            queries_dir.mkdir(exist_ok=True)
            example_file = queries_dir / "example.sql"
            if not example_file.exists():
                example_file.write_text(_EXAMPLE_QUERY, encoding="utf-8")
                created.append(example_file)
    console.print("[green]TraceImpact initialised.[/green]")
    for path in created:
        console.print(f"  created {path}")
    if discovery.frameworks:
        console.print("  detected: " + escape(", ".join(discovery.frameworks)))
    if discovery.query_files:
        console.print(
            f"  using {len(discovery.query_files)} discovered query file(s) ({discovery.query_count} queries)"
        )
    elif exported_queries:
        console.print(
            f"  exported {len(discovery.embedded_queries)} SQL query(ies) found in application code to queries/discovered.sql"
        )
    if discovery.migration_dir:
        console.print(
            f"  migrations: {discovery.relative(discovery.migration_dir)} ({discovery.schema_change_count} schema change(s))"
        )
    if discovery.suggested_database_url:
        console.print(
            f"  database: {escape(mask_dsn(discovery.suggested_database_url))} "
            f"({escape(discovery.database_candidates[0].source)})"
        )
    elif not database_url:
        console.print("  database: [yellow]not discovered[/yellow] — set TRACEIMPACT_DATABASE_URL or edit traceimpact.yml")
    for warning in discovery.warnings:
        console.print(f"  [yellow]warning:[/yellow] {escape(warning)}")
    if os.name == "nt":
        env_example = '$env:TRACEIMPACT_DATABASE_URL = "postgresql://user:pass@localhost:5432/mydb"'
    else:
        env_example = "export TRACEIMPACT_DATABASE_URL=postgresql://user:pass@localhost:5432/mydb"
    console.print(
        "\nNext steps (local-first; no account or cloud required):\n"
        f"  1. Set your database URL:  {env_example}\n"
        "     (or put TRACEIMPACT_DATABASE_URL=... in a .env file and keep secrets out of git)\n"
        "  2. Verify setup:           traceimpact doctor\n"
        "  3. Review discovered SQL:  traceimpact scan --write-queries queries/discovered.sql\n"
        "  4. Capture a baseline:     traceimpact benchmark --label main\n"
        "  5. Analyse plans:          traceimpact analyze\n"
        "  6. Check for regressions:  traceimpact check --baseline main"
    )


def _index_report(config: Config, run, queries, db_override, *, use_hypopg: bool, enabled: bool):
    if not enabled:
        return None
    adapter = None
    try:
        if use_hypopg and (config.isolation.mode or "none").lower() == "none":
            dsn = config.database_url(db_override)
            if dsn:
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
                    adapter = None
                    raise
        return index_report_for_run(run, queries, config, adapter=adapter, use_hypopg=use_hypopg)
    except Exception as exc:  # index advice should never break the main flow
        console.print(f"[yellow]Index recommendation skipped: {escape(str(exc))}[/yellow]")
        return None
    finally:
        if adapter is not None:
            adapter.close()


# ---------------------------------------------------------------------------
# analyze
# ---------------------------------------------------------------------------


@click.command("analyze")
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to traceimpact.yml.")
@click.option("--db", "db_override", default=None, help="Database URL override.")
@click.option("--queries", multiple=True, type=click.Path(), help="Query files/dirs/globs (overrides config).")
@click.option("--iterations", type=int, default=None, help="Measured iterations per query.")
@click.option("--warmup", type=int, default=None, help="Warmup iterations per query.")
@click.option("--concurrency", type=int, default=None, help="Concurrent benchmark workers.")
@click.option("--profile", type=click.Choice(["quick", "standard", "thorough"]), default=None, help="Benchmark sampling profile.")
@click.option("--cache-mode", type=click.Choice(["warm", "cold"]), default=None, help="Cache policy recorded for the run.")
@click.option("--dataset-sizes", multiple=True, type=int, help="Dataset sizes to benchmark.")
@click.option("--no-isolation", is_flag=True, help="Run against the configured database (skip scratch/docker).")
@click.option("--index/--no-index", default=False, help="Also produce index recommendations.")
@click.option("--hypopg/--no-hypopg", default=True, help="Use HypoPG (when installed) to verify index candidates.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown", "html"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None, help="Report output file.")
@click.option("--save", is_flag=True, help="Save the benchmark run in the metadata store.")
def analyze_cmd(
    config_path,
    db_override,
    queries,
    iterations,
    warmup,
    concurrency,
    profile,
    cache_mode,
    dataset_sizes,
    no_isolation,
    index,
    hypopg,
    fmt,
    output,
    save,
) -> None:
    """Capture execution plans, measure queries and diagnose performance issues."""
    config = load_config(config_path)
    query_list = resolve_queries(config, queries or None)
    options = make_executor_options(
        config,
        iterations=iterations,
        warmup=warmup,
        concurrency=concurrency,
        profile=profile,
        cache_mode=cache_mode,
    )
    runs = run_benchmark(
        config,
        query_list,
        dsn_override=db_override,
        use_isolation=False if no_isolation else None,
        dataset_sizes=parse_dataset_sizes(dataset_sizes),
        options=options,
        kind="analyze",
    )
    run = runs[0]
    if save or len(runs) > 1:
        with open_store(config) as store:
            for r in runs:
                store.save_run(r)
    diagnostics = diagnostics_for_run(run, config)
    index_report = _index_report(config, run, query_list, db_override, use_hypopg=hypopg, enabled=index)
    report = build_report(
        config=config,
        title=f"TraceImpact Analysis — {config.project}",
        kind="analysis",
        run=run,
        diagnostics=diagnostics,
        index_report=index_report,
    )
    emit_report(report, fmt=fmt, output=output)


# ---------------------------------------------------------------------------
# benchmark
# ---------------------------------------------------------------------------


@click.command("benchmark")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--label", default=None, help="Save resulting baselines under this label.")
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=None)
@click.option("--profile", type=click.Choice(["quick", "standard", "thorough"]), default=None, help="Benchmark sampling profile.")
@click.option("--cache-mode", type=click.Choice(["warm", "cold"]), default=None, help="Cache policy recorded for the run.")
@click.option("--dataset-sizes", multiple=True, type=int)
@click.option("--no-isolation", is_flag=True)
@click.option("--no-save", is_flag=True, help="Do not save the run or baselines.")
@click.option("--index", "with_index", is_flag=True, help="Include index recommendations in the report.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown", "html"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None)
def benchmark_cmd(
    config_path,
    db_override,
    queries,
    label,
    iterations,
    warmup,
    concurrency,
    profile,
    cache_mode,
    dataset_sizes,
    no_isolation,
    no_save,
    with_index,
    fmt,
    output,
) -> None:
    """Benchmark queries and (by default) store baselines."""
    config = load_config(config_path)
    query_list = resolve_queries(config, queries or None)
    options = make_executor_options(
        config,
        iterations=iterations,
        warmup=warmup,
        concurrency=concurrency,
        profile=profile,
        cache_mode=cache_mode,
    )
    runs = run_benchmark(
        config,
        query_list,
        dsn_override=db_override,
        use_isolation=False if no_isolation else None,
        dataset_sizes=parse_dataset_sizes(dataset_sizes),
        options=options,
        kind="benchmark",
    )

    store = None if no_save else open_store(config)
    try:
        for i, run in enumerate(runs):
            saved_baselines = []
            if store is not None:
                store.save_run(run)
                saved_baselines = store.save_run_as_baselines(run, label=label)
            diagnostics = diagnostics_for_run(run, config)
            index_report = _index_report(config, run, query_list, db_override, use_hypopg=False, enabled=with_index)
            title = f"TraceImpact Benchmark — {config.project}" + (f" (dataset {run.dataset_size})" if run.dataset_size else "")
            report = build_report(
                config=config,
                title=title,
                kind="benchmark",
                run=run,
                diagnostics=diagnostics,
                index_report=index_report,
            )
            out = output
            if output and len(runs) > 1:
                out = _suffixed(output, i + 1, run.dataset_size)
            emit_report(report, fmt=fmt, output=out)
            if store is not None and saved_baselines:
                console.print(
                    f"[green]Saved {len(saved_baselines)} baseline(s)[/green]"
                    + (f" under label '[bold]{label}[/bold]'" if label else "")
                    + f" · run id [bold]{run.id}[/bold]"
                )
            failures = run.failures()
            if failures:
                console.print(f"[yellow]{len(failures)} query(ies) failed:[/yellow] " + ", ".join(q.query_id for q in failures))
    finally:
        if store is not None:
            store.close()


def _suffixed(path: str, index: int, dataset_size: Optional[int]) -> str:
    p = Path(path)
    suffix = f".ds{dataset_size}" if dataset_size is not None else f".{index}"
    return str(p.with_name(f"{p.stem}{suffix}{p.suffix}"))


# ---------------------------------------------------------------------------
# compare / gate
# ---------------------------------------------------------------------------


def _perform_comparison(
    config: Config,
    *,
    baseline_ref: Optional[str],
    run_id: Optional[str],
    queries: tuple[str, ...],
    db_override: Optional[str],
    iterations: Optional[int],
    warmup: Optional[int],
    concurrency: Optional[int],
    dataset_sizes: tuple[int, ...],
    no_isolation: bool,
    store,
    profile: Optional[str] = None,
    cache_mode: Optional[str] = None,
) -> tuple[list[tuple[object, object]], Optional[str]]:
    """Run (or load) a benchmark and compare it with baselines.

    Returns a list of ``(run, comparison)`` pairs and the resolved baseline label.
    """
    baselines, resolved_label = store.resolve_baselines(baseline_ref)
    if not baselines:
        raise StorageError(
            "No baselines available to compare against.",
            hint="Create one first: traceimpact benchmark --label main",
        )
    if run_id:
        run = store.get_run(run_id)
        if run is None:
            raise StorageError(f"Run '{run_id}' not found.")
        runs = [run]
    else:
        query_list = resolve_queries(config, queries or None)
        options = make_executor_options(
            config,
            iterations=iterations,
            warmup=warmup,
            concurrency=concurrency,
            profile=profile,
            cache_mode=cache_mode,
        )
        runs = run_benchmark(
            config,
            query_list,
            dsn_override=db_override,
            use_isolation=False if no_isolation else None,
            dataset_sizes=parse_dataset_sizes(dataset_sizes),
            options=options,
            kind="compare",
        )
        for run in runs:
            store.save_run(run)
    pairs = []
    for run in runs:
        comparison = compare_run(
            baselines,
            run,
            thresholds=config.thresholds,
            regression_config=config.regression,
            baseline_label=resolved_label,
        )
        store.save_comparison(comparison)
        pairs.append((run, comparison))
    return pairs, resolved_label


@click.command("compare")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--baseline", "baseline_ref", default=None, help="Baseline label, baseline id, or 'latest' (default).")
@click.option("--run", "run_id", default=None, help="Compare a stored run instead of benchmarking now.")
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=None)
@click.option("--profile", type=click.Choice(["quick", "standard", "thorough"]), default=None, help="Benchmark sampling profile.")
@click.option("--cache-mode", type=click.Choice(["warm", "cold"]), default=None, help="Cache policy recorded for the run.")
@click.option("--dataset-sizes", multiple=True, type=int)
@click.option("--no-isolation", is_flag=True)
@click.option("--fail-on", type=click.Choice(["none", "warning", "critical"]), default="none", show_default=True)
@click.option("--index", "with_index", is_flag=True)
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown", "html"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None)
def compare_cmd(
    config_path,
    db_override,
    baseline_ref,
    run_id,
    queries,
    iterations,
    warmup,
    concurrency,
    profile,
    cache_mode,
    dataset_sizes,
    no_isolation,
    fail_on,
    with_index,
    fmt,
    output,
) -> None:
    """Compare current performance against a stored baseline."""
    config = load_config(config_path)
    with open_store(config) as store:
        pairs, _ = _perform_comparison(
            config,
            baseline_ref=baseline_ref,
            run_id=run_id,
            queries=queries,
            db_override=db_override,
            iterations=iterations,
            warmup=warmup,
            concurrency=concurrency,
            dataset_sizes=dataset_sizes,
            no_isolation=no_isolation,
            store=store,
            profile=profile,
            cache_mode=cache_mode,
        )
        failing = None
        for i, (run, comparison) in enumerate(pairs):
            query_list = resolve_queries(config, queries or None) if with_index else []
            index_report = (
                _index_report(config, run, query_list, db_override, use_hypopg=False, enabled=True)
                if with_index
                else None
            )
            report = build_report(
                config=config,
                title=f"TraceImpact Comparison — {config.project}",
                kind="comparison",
                run=run,
                comparison=comparison,
                diagnostics=diagnostics_for_run(run, config),
                index_report=index_report,
            )
            out = _suffixed(output, i + 1, run.dataset_size) if (output and len(pairs) > 1) else output
            emit_report(report, fmt=fmt, output=out)
            if failing is None and fail_on_threshold(comparison, fail_on):
                failing = comparison
        if failing is not None:
            exit_with_gate(failing, fail_on)


@click.command("gate")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--baseline", "baseline_ref", default=None, help="Baseline label/id (default: ci.baseline).")
@click.option("--fail-on", type=click.Choice(["none", "warning", "critical"]), default=None, help="Default: ci.fail_on, then thresholds.gate_fail_on.")
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=None)
@click.option("--dataset-sizes", multiple=True, type=int)
@click.option("--no-isolation", is_flag=True)
@click.option("--report-dir", default=None, help="Directory for HTML/JSON/Markdown reports (default: project root).")
@click.option("--html/--no-html", default=True, help="Write the HTML report.")
@click.option("--json/--no-json", "write_json", default=True, show_default=True, help="Write the JSON report.")
@click.option("--markdown/--no-markdown", default=True, help="Write the Markdown report.")
@click.option("--update-baseline", is_flag=True, help="Save the current run as the new baseline for the baseline label.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown"]), default="terminal", show_default=True)
def gate_cmd(
    config_path,
    db_override,
    baseline_ref,
    fail_on,
    queries,
    iterations,
    warmup,
    concurrency,
    dataset_sizes,
    no_isolation,
    report_dir,
    html,
    write_json,
    markdown,
    update_baseline,
    fmt,
) -> None:
    """CI gate: benchmark, compare against a baseline, write reports and fail on regressions."""
    config = load_config(config_path)
    baseline_ref = baseline_ref or config.ci.baseline
    fail_on = fail_on or config.ci.fail_on or config.thresholds.gate_fail_on
    report_root = Path(report_dir) if report_dir else Path(config.project_root or Path.cwd())

    with open_store(config) as store:
        pairs, resolved_label = _perform_comparison(
            config,
            baseline_ref=baseline_ref,
            run_id=None,
            queries=queries,
            db_override=db_override,
            iterations=iterations,
            warmup=warmup,
            concurrency=concurrency,
            dataset_sizes=dataset_sizes,
            no_isolation=no_isolation,
            store=store,
        )
        failing = False
        worst_pair = pairs[0]
        json_reports = []
        for i, (run, comparison) in enumerate(pairs):
            diagnostics = diagnostics_for_run(run, config)
            report = build_report(
                config=config,
                title=f"TraceImpact Gate — {config.project}",
                kind="gate",
                run=run,
                comparison=comparison,
                diagnostics=diagnostics,
            )
            if fmt == "json":
                json_reports.append(report)
            elif fmt == "terminal":
                emit_report(report, fmt=fmt, quiet=(len(pairs) > 1 and i > 0))
            else:
                emit_report(report, fmt=fmt)
            written: list[str] = []
            suffix = f".ds{run.dataset_size}" if (len(pairs) > 1 and run.dataset_size is not None) else (f".{i + 1}" if len(pairs) > 1 else "")
            if html:
                path = report_root / _with_suffix(config.ci.report, suffix)
                write_report(report, path, fmt="html")
                store.save_report(kind="gate", format="html", path=str(path), metadata={"run_id": run.id, "verdict": comparison.verdict})
                written.append(str(path))
            if write_json:
                path = report_root / _with_suffix(config.ci.json_report, suffix)
                write_report(report, path, fmt="json")
                store.save_report(kind="gate", format="json", path=str(path), metadata={"run_id": run.id, "verdict": comparison.verdict})
                written.append(str(path))
            if markdown:
                path = report_root / _with_suffix(config.ci.markdown_report, suffix)
                write_report(report, path, fmt="markdown")
                store.save_report(kind="gate", format="markdown", path=str(path), metadata={"run_id": run.id, "verdict": comparison.verdict})
                written.append(str(path))
            if fmt != "json":
                for path in written:
                    console.print(f"[green]Report written to[/green] {path}")
            if fail_on_threshold(comparison, fail_on):
                failing = True
                worst_pair = (run, comparison)
            if update_baseline and not update_baseline_failed(comparison):
                store.save_run_as_baselines(run, label=resolved_label or baseline_ref)

        if fmt == "json":
            if len(json_reports) == 1:
                print(to_json(json_reports[0]))
            else:
                print(json.dumps([json.loads(to_json(report)) for report in json_reports], indent=2))
        if failing:
            run, comparison = worst_pair
            exit_with_gate(comparison, fail_on)


def update_baseline_failed(comparison) -> bool:
    return any(f.classification in {"regression", "error"} for f in comparison.findings)


def _with_suffix(name: str, suffix: str) -> str:
    if not suffix:
        return name
    p = Path(name)
    return str(p.with_name(f"{p.stem}{suffix}{p.suffix}"))


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


@click.command("report")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--run", "run_id", default="latest", show_default=True, help="Stored run id or 'latest'.")
@click.option("--comparison", "comparison_id", default=None, help="Stored comparison id or 'latest'.")
@click.option("--index", "with_index", is_flag=True, help="Include index recommendations.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json", "md", "markdown", "html"]), default="html", show_default=True)
@click.option("--output", "-o", default=None, help="Output file (default: traceimpact-report.<ext>).")
def report_cmd(config_path, run_id, comparison_id, with_index, fmt, output) -> None:
    """Generate a report from a stored benchmark run and/or comparison."""
    config = load_config(config_path)
    with open_store(config) as store:
        run = None
        if run_id:
            if run_id == "latest":
                runs = store.list_runs(limit=1)
                if not runs:
                    raise StorageError("No stored runs found.", hint="Run 'traceimpact benchmark' or 'traceimpact analyze --save' first.")
                run = store.get_run(runs[0]["id"])
            else:
                run = store.get_run(run_id)
                if run is None:
                    raise StorageError(f"Run '{run_id}' not found.")
        comparison = None
        if comparison_id:
            if comparison_id == "latest":
                comps = store.list_comparisons(limit=1)
                if not comps:
                    raise StorageError("No stored comparisons found.", hint="Run 'traceimpact compare' or 'traceimpact gate' first.")
                comparison = store.get_comparison(comps[0]["id"])
            else:
                comparison = store.get_comparison(comparison_id)
                if comparison is None:
                    raise StorageError(f"Comparison '{comparison_id}' not found.")
        if run is None and comparison is None:
            raise StorageError("Nothing to report: no run or comparison selected.")

        diagnostics = diagnostics_for_run(run, config) if run is not None else []
        index_report = None
        if with_index and run is not None:
            queries = resolve_queries(config, None)
            index_report = index_report_for_run(run, queries, config, adapter=None, use_hypopg=False)
        title = f"TraceImpact Report — {config.project}"
        report = build_report(
            config=config,
            title=title,
            kind="report",
            run=run,
            comparison=comparison,
            diagnostics=diagnostics,
            index_report=index_report,
        )
        emit_report(report, fmt=fmt, output=output)
        if fmt not in {"terminal"}:
            path = output or {
                "json": "traceimpact-report.json",
                "md": "traceimpact-report.md",
                "markdown": "traceimpact-report.md",
                "html": "traceimpact-report.html",
            }.get(fmt, "traceimpact-report.out")
            try:
                store.save_report(kind="report", format=fmt, path=str(path))
            except Exception:
                pass


# ---------------------------------------------------------------------------
# doctor / version
# ---------------------------------------------------------------------------


@click.command("doctor")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
def doctor_cmd(config_path, db_override) -> None:
    """Check configuration, database connectivity, extensions and tooling."""
    table = Table(title="TraceImpact doctor", header_style="bold")
    table.add_column("Check")
    table.add_column("Status")
    table.add_column("Detail")

    def add(name: str, ok: Optional[bool], detail: str) -> None:
        status = "[green]OK[/green]" if ok else ("[yellow]WARN[/yellow]" if ok is None else "[red]FAIL[/red]")
        table.add_row(name, status, escape(detail))

    add(
        "Platform",
        True,
        f"traceimpact {__version__} on Python {platform.python_version()} ({platform.system()} {platform.release()})",
    )

    try:
        config = load_config(config_path)
    except TraceImpactError as exc:
        add("Configuration", False, str(exc).splitlines()[0])
        console.print(table)
        raise
    add("Configuration", True, f"{config.source_path or 'defaults (no traceimpact.yml found)'} (project: {config.project})")
    add(
        "Benchmark policy",
        True,
        f"profile={config.benchmarks.profile}, cache_mode={config.benchmarks.cache_mode}, "
        f"iterations={config.benchmarks.iterations}, warmup={config.benchmarks.warmup}, "
        f"concurrency={config.benchmarks.concurrency}, isolation={config.isolation.mode}",
    )

    if db_override:
        dsn = db_override
        dsn_source = "--db"
        try:
            validate_database_url(dsn, source="--db")
        except TraceImpactError as exc:
            add("Database URL", False, f"{exc.message} {exc.hint or ''}".strip())
            dsn = None
    else:
        dsn = config.database_url()
        if config.database.url:
            dsn_source = config.source_path or "traceimpact.yml"
        elif env_lookup("TRACEIMPACT_DATABASE_URL") or env_lookup("DATABASE_URL"):
            dsn_source = "environment (TRACEIMPACT_DATABASE_URL/DATABASE_URL)"
        else:
            dsn_source = "none"
    if dsn is None and not db_override:
        add("Database URL", False, "not configured (set database.url, --db or TRACEIMPACT_DATABASE_URL)")
    elif dsn:
        masked = mask_dsn(dsn)
        try:
            adapter = create_adapter(
                dsn,
                adapter=config.database.adapter,
                connect_timeout=config.database.connect_timeout,
                statement_timeout_ms=config.database.statement_timeout_ms,
            )
            adapter.connect()
            add("Database connection", True, f"{masked} (source: {dsn_source}) - server {adapter.server_version()}")
            has_pgss = adapter.has_extension("pg_stat_statements")
            add("pg_stat_statements", has_pgss, "workload profile/replay available" if has_pgss else "optional: CREATE EXTENSION pg_stat_statements")
            if hasattr(adapter, "hypopg_status"):
                hypopg_state = adapter.hypopg_status()
                hypopg_installed = bool(hypopg_state.get("installed"))
                hypopg_available = bool(hypopg_state.get("available"))
                if hypopg_installed:
                    version = hypopg_state.get("installed_version") or ""
                    hypopg_detail = f"hypothetical index verification available (version {version})".strip()
                elif hypopg_available:
                    version = hypopg_state.get("default_version") or ""
                    hypopg_detail = (
                        f"available on server (version {version}) but not enabled; "
                        "run CREATE EXTENSION hypopg; in the target/isolated database"
                    ).strip()
                else:
                    hypopg_detail = "not installed/available (optional; install HypoPG for hypothetical-index verification)"
                add("HypoPG", hypopg_installed, hypopg_detail)
            else:
                has_hypopg = adapter.has_extension("hypopg")
                add("HypoPG", has_hypopg, "hypothetical index verification available" if has_hypopg else "optional: CREATE EXTENSION hypopg")
            adapter.close()
        except TraceImpactError as exc:
            message = str(exc)
            add("Database connection", False, f"{masked} (source: {dsn_source}): {message.splitlines()[0]}")
            add("Connection hint", None, connection_failure_hint(message))
        except Exception as exc:  # pragma: no cover - defensive
            add("Database connection", False, f"{masked} (source: {dsn_source}): {exc}")
            add("Connection hint", None, connection_failure_hint(str(exc)))

    docker_ok = docker_available()
    if docker_ok:
        docker_detail = "available for isolation.mode=docker"
    else:
        from traceimpact.benchmark.isolation import docker_unavailable_reason

        docker_detail = f"{docker_unavailable_reason()} (use isolation.mode=scratch or none)"
    add("Docker", docker_ok, docker_detail)
    git_ok = is_git_repo(config.project_root)
    add("Git repository", git_ok, "commit metadata will be recorded" if git_ok else "not a git repo (commit metadata unavailable)")

    try:
        with open_store(config) as store:
            stats = store.stats()
        add("Metadata store", True, f"{config.metadata_path()} - {stats['baselines']} baselines, {stats['runs']} runs")
    except TraceImpactError as exc:
        add("Metadata store", False, str(exc).splitlines()[0])

    try:
        patterns = list(config.benchmarks.queries)
        files = resolve_query_globs(patterns, base_dir=config.project_root) if patterns else []
        add("Query files", True if files else None, f"{len(files)} file(s) matched" if files else "no query files matched benchmarks.queries")
    except Exception as exc:
        add("Query files", False, str(exc))

    try:
        migrations_dir = config.benchmarks.migrations_dir
        if migrations_dir:
            from traceimpact.benchmark.seeding import migration_files

            count = len(migration_files(config))
            add("Migrations", True if count else None, f"{count} file(s) in {migrations_dir}" if count else f"no SQL files found in {migrations_dir}")
        else:
            add("Migrations", None, "not configured (optional: set benchmarks.migrations_dir for drift/impact)")
    except Exception as exc:
        add("Migrations", None, f"could not inspect migrations: {exc}")

    seed_parts = [part for part in (config.benchmarks.seed_script, config.benchmarks.seed_sql) if part]
    add("Seed data", True if seed_parts else None, ", ".join(seed_parts) if seed_parts else "not configured (optional: benchmarks.seed_script or seed_sql)")

    console.print(table)
    console.print("Reminder: TraceImpact is local-first; it uses no hosted account, dashboard or telemetry.")


@click.command("version")
def version_cmd() -> None:
    """Print the TraceImpact version."""
    click.echo(f"traceimpact {__version__}")
