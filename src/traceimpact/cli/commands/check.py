"""``traceimpact check``: PR / local performance gate with changed-query selection.

Extends the existing ``gate`` workflow with:

* provider/PR context detection (GitHub first, local fallback);
* changed-query selection driven by the impact engine (schema, SQL and code);
* baseline resolution against the target branch (``ci.baseline``);
* Markdown summaries published as a GitHub Check run and an idempotent PR
  comment (or printed locally);
* the same stable exit codes as ``gate`` (0 pass, 10 regression detected).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

import click
from rich.markup import escape

from traceimpact.analysis.regression import compare_run
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.ci import (
    SUMMARY_MARKER,
    build_pr_summary,
    check_conclusion,
    check_title,
    detect_pr_context,
    get_provider,
)
from traceimpact.cli.commands.core import _with_suffix
from traceimpact.cli.helpers import (
    build_report,
    console,
    diagnostics_for_run,
    emit_report,
    exit_with_gate,
    fail_on_threshold,
    make_executor_options,
    open_store,
    parse_dataset_sizes,
    print_json,
    resolve_queries,
)
from traceimpact.config import load_config
from traceimpact.errors import StorageError
from traceimpact.impact import analyze_impact, select_changed_queries
from traceimpact.impact.selection import ChangeSelection, detect_changed_files, resolve_base_ref
from traceimpact.models.impact import ImpactRecord
from traceimpact.models.query import Query
from traceimpact.reporting.renderers import write_report


def _baselines_for_queries(baselines, selected: list[Query]):
    """Restrict baselines to the selected queries (avoid 'missing' noise)."""
    selected_ids = {q.id for q in selected}
    selected_fps = {q.fingerprint for q in selected if q.fingerprint}
    filtered = {
        key: baseline
        for key, baseline in baselines.items()
        if re.sub(r"#\d+$", "", baseline.query_id) in selected_ids
        or (baseline.query_fingerprint and baseline.query_fingerprint in selected_fps)
    }
    return filtered


def _persist_impact(store, impact: Optional[ImpactRecord], *, persist_empty: bool = False) -> None:
    if impact is None:
        return
    # In all-queries mode, do not create noise records when the change set
    # affects nothing: only schema changes, affected queries or changed SQL
    # queries are worth storing. Changed-query selection (mode none) keeps the
    # record for traceability.
    if impact.changes or impact.affected_queries or impact.changed_sql_queries or (
        persist_empty and impact.changed_files
    ):
        try:
            store.save_impact(impact)
        except Exception as exc:  # persistence must not break the check
            console.print(f"[yellow]Could not persist impact record: {escape(str(exc))}[/yellow]")


@click.command("check")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--baseline", "baseline_ref", default=None, help="Baseline label/id (default: ci.baseline).")
@click.option("--base", "base_ref", default=None, help="Base git ref for change detection (default: PR base branch).")
@click.option("--fail-on", type=click.Choice(["none", "warning", "critical"]), default=None, help="Default: ci.fail_on, then thresholds.gate_fail_on.")
@click.option("--queries", multiple=True, type=click.Path(), help="Query files/dirs/globs (overrides config).")
@click.option("--all-queries", is_flag=True, help="Benchmark all configured queries instead of changed-query selection.")
@click.option("--no-impact", is_flag=True, help="Skip schema/code impact analysis (implies benchmarking all queries).")
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=None)
@click.option("--profile", type=click.Choice(["quick", "standard", "thorough"]), default=None, help="Benchmark sampling profile.")
@click.option("--cache-mode", type=click.Choice(["warm", "cold"]), default=None, help="Cache policy recorded for the run.")
@click.option("--dataset-sizes", multiple=True, type=int)
@click.option("--no-isolation", is_flag=True)
@click.option("--report-dir", default=None, help="Directory for HTML/JSON/Markdown reports (default: project root).")
@click.option("--html/--no-html", default=True, help="Write the HTML report.")
@click.option("--json/--no-json", "write_json", default=True, show_default=True, help="Write the JSON report.")
@click.option("--markdown/--no-markdown", default=True, help="Write the Markdown report.")
@click.option("--publish/--no-publish", "publish", default=True, help="Publish check run / PR comment when a provider is configured.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None, help="Write the JSON check summary to this file (--format json).")
def check_cmd(
    config_path,
    db_override,
    baseline_ref,
    base_ref,
    fail_on,
    queries,
    all_queries,
    no_impact,
    iterations,
    warmup,
    concurrency,
    profile,
    cache_mode,
    dataset_sizes,
    no_isolation,
    report_dir,
    html,
    write_json,
    markdown,
    publish,
    fmt,
    output,
) -> None:
    """PR / local check: benchmark affected queries, compare with the target baseline and report.

    In GitHub Actions a Check run and an idempotent PR comment are published
    when a token is available; locally the same Markdown summary is printed.
    Exit codes: 0 pass (or nothing affected), 10 regressions exceed the fail-on
    policy, 2/3/6/7/8 for configuration/connection/benchmark/isolation/storage
    errors.
    """
    config = load_config(config_path)
    context = detect_pr_context(config)
    fail_on = fail_on or config.ci.fail_on or config.thresholds.gate_fail_on
    baseline_ref = baseline_ref or config.ci.baseline
    base_ref = base_ref or context.base_ref
    report_root = Path(report_dir) if report_dir else Path(config.project_root or Path.cwd())
    root = Path(config.project_root or Path.cwd())

    query_list = resolve_queries(config, queries or None)

    with open_store(config) as store:
        selection: ChangeSelection
        impact: Optional[ImpactRecord] = None
        if all_queries or no_impact or not config.ci.changed_queries_only:
            effective_base = resolve_base_ref(root, base_ref) if base_ref else None
            changed = detect_changed_files(config, effective_base)
            selection = ChangeSelection(
                changed_files=changed,
                all_query_ids=[q.id for q in query_list],
                mode="all",
            )
            if no_impact:
                selection.notes.append("Impact analysis disabled (--no-impact); benchmarking the full workload.")
            elif not config.ci.changed_queries_only:
                selection.notes.append("ci.changed_queries_only is false; benchmarking the full workload.")
            else:
                selection.notes.append("Benchmarking the full workload (--all-queries).")
            if changed and not no_impact:
                impact = analyze_impact(
                    config,
                    query_list,
                    changed_files=changed,
                    base_ref=effective_base,
                    include_latest=False,
                    store=store,
                )
                _persist_impact(store, impact)
            selection.impact = impact
        else:
            selection = select_changed_queries(
                config,
                query_list,
                base_ref=base_ref,
                changed_queries_only=True,
                store=store,
            )
            impact = selection.impact
            _persist_impact(store, impact, persist_empty=True)

        selected_queries = selection.selected_queries(query_list)
        pairs: list[tuple[object, object]] = []
        failing = False
        worst_comparison = None
        resolved_label: Optional[str] = None
        written_paths: list[str] = []

        if selected_queries:
            baselines, resolved_label = store.resolve_baselines(baseline_ref)
            if not baselines:
                raise StorageError(
                    "No baselines available to compare against.",
                    hint="Capture a baseline on the base branch first: traceimpact benchmark --label main",
                )
            compare_baselines = _baselines_for_queries(baselines, selected_queries)
            if not compare_baselines:
                raise StorageError(
                    "No stored baselines match the selected queries.",
                    hint="Capture a baseline on the base branch for these queries: "
                    "traceimpact benchmark --label main",
                )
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
                selected_queries,
                dsn_override=db_override,
                use_isolation=False if no_isolation else None,
                dataset_sizes=parse_dataset_sizes(dataset_sizes),
                options=options,
                kind="check",
            )
            for run in runs:
                store.save_run(run)
                comparison = compare_run(
                    compare_baselines,
                    run,
                    thresholds=config.thresholds,
                    regression_config=config.regression,
                    baseline_label=resolved_label,
                )
                store.save_comparison(comparison)
                pairs.append((run, comparison))

            for i, (run, comparison) in enumerate(pairs):
                diagnostics = diagnostics_for_run(run, config)
                report = build_report(
                    config=config,
                    title=f"TraceImpact Check — {config.project}",
                    kind="check",
                    run=run,
                    comparison=comparison,
                    diagnostics=diagnostics,
                )
                if fmt == "terminal":
                    emit_report(report, fmt="terminal", quiet=(len(pairs) > 1 and i > 0))
                suffix = (
                    f".ds{run.dataset_size}"
                    if (len(pairs) > 1 and run.dataset_size is not None)
                    else (f".{i + 1}" if len(pairs) > 1 else "")
                )
                if html:
                    path = report_root / _with_suffix(config.ci.report, suffix)
                    write_report(report, path, fmt="html")
                    store.save_report(
                        kind="check",
                        format="html",
                        path=str(path),
                        metadata={"run_id": run.id, "verdict": comparison.verdict},
                    )
                    written_paths.append(str(path))
                if write_json:
                    path = report_root / _with_suffix(config.ci.json_report, suffix)
                    write_report(report, path, fmt="json")
                    store.save_report(
                        kind="check",
                        format="json",
                        path=str(path),
                        metadata={"run_id": run.id, "verdict": comparison.verdict},
                    )
                    written_paths.append(str(path))
                if markdown:
                    path = report_root / _with_suffix(config.ci.markdown_report, suffix)
                    write_report(report, path, fmt="markdown")
                    store.save_report(
                        kind="check",
                        format="markdown",
                        path=str(path),
                        metadata={"run_id": run.id, "verdict": comparison.verdict},
                    )
                    written_paths.append(str(path))
                if fail_on_threshold(comparison, fail_on):
                    failing = True
                    worst_comparison = comparison
        else:
            selection.notes.append("No queries selected for benchmarking.")

        summary = build_pr_summary(
            config=config,
            context=context,
            selection=selection,
            pairs=pairs,
            impact=impact,
            fail_on=fail_on,
            failing=failing,
            report_paths=written_paths,
            extra_notes=context.notes or None,
        )

        publish_results = []
        if publish:
            provider = get_provider(context, config)
            if config.ci.publish_check:
                publish_results.append(
                    provider.publish_check(
                        name=config.ci.check_name,
                        head_sha=context.head_sha,
                        conclusion=check_conclusion(failing),
                        title=check_title(pairs, failing, fail_on),
                        summary=summary,
                        external_id=impact.id if impact is not None else None,
                    )
                )
            if config.ci.publish_comment and context.is_pull_request and context.pr_number:
                publish_results.append(
                    provider.publish_comment(
                        pr_number=context.pr_number,
                        body=summary,
                        marker=SUMMARY_MARKER,
                    )
                )

        if fmt == "json":
            payload = {
                "ok": not failing,
                "fail_on": fail_on,
                "baseline": resolved_label or baseline_ref,
                "context": context.to_dict(),
                "selection": selection.to_dict(),
                "impact_id": impact.id if impact is not None else None,
                "pairs": [
                    {
                        "run_id": getattr(run, "id", ""),
                        "dataset_size": getattr(run, "dataset_size", None),
                        "comparison": comparison.model_dump(mode="json"),
                    }
                    for run, comparison in pairs
                ],
                "reports": written_paths,
                "published": [result.to_dict() for result in publish_results],
                "summary": summary,
            }
            if output:
                target = Path(output)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
                console.print(f"[green]Check summary written to[/green] {target}")
            else:
                print_json(payload)
        else:
            for path in written_paths:
                console.print(f"[green]Report written to[/green] {path}")
            for result in publish_results:
                if result.skipped:
                    console.print(f"[dim]Publish {result.kind} skipped: {escape(result.detail)}[/dim]")
                elif result.ok:
                    console.print(
                        f"[green]Published {result.kind}:[/green] {escape(result.detail)}"
                        + (f" {escape(result.url)}" if result.url else "")
                    )
                else:
                    console.print(f"[yellow]Publish {result.kind} failed:[/yellow] {escape(result.detail)}")
            click.echo("")
            click.echo(summary)

        if failing and worst_comparison is not None:
            exit_with_gate(worst_comparison, fail_on)


__all__ = ["check_cmd"]
