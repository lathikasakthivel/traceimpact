"""``traceimpact runtime``: application runtime capture analysis and comparison.

Two focused commands:

* ``runtime analyze`` - analyze a capture JSON file or ``stored:LABEL`` for
  N+1 candidates, query/endpoint mapping and request/database correlation;
  optionally persist it under a label in the local metadata store.
* ``runtime compare`` - compare a before and after capture endpoint-by-endpoint
  and optionally fail (exit 10) on a regressed or mixed verdict.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.cli.helpers import console, open_store
from traceimpact.config import Config, load_config
from traceimpact.errors import ConfigurationError, RegressionDetected
from traceimpact.models.runtime import (
    RepeatedPattern,
    RuntimeAnalysis,
    RuntimeCapture,
    RuntimeComparisonReport,
)
from traceimpact.runtime.analyzer import analyze_capture
from traceimpact.runtime.capture import resolve_capture_ref
from traceimpact.runtime.compare import compare_captures

_TOP = 20


def _fmt(value: Optional[float], digits: int = 3, unit: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}{unit}"


def _pct(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.1f}%"


def _short(text: str, limit: int = 72) -> str:
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 3] + "..."


def _stored_getter(config: Config):
    def getter(label: str) -> Optional[RuntimeCapture]:
        with open_store(config) as store:
            return store.get_runtime_capture_by_label(label)

    return getter


def _resolve_capture_ref(config: Config, ref: str) -> RuntimeCapture:
    getter = _stored_getter(config) if ref.startswith("stored:") else None
    return resolve_capture_ref(ref, get_stored=getter)


def _write_json_output(payload: str, output: str, kind: str) -> None:
    target = Path(output)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(payload + "\n", encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"Could not write {kind} to {target}: {exc}") from exc
    console.print(f"[green]Runtime {kind} written to[/green] {escape(str(target))}")


def _render_patterns(findings: list[RepeatedPattern], *, n_plus_one: bool) -> None:
    if n_plus_one:
        console.print("\n[bold]N+1 candidates (parameter-varying repeats)[/bold]")
    else:
        console.print("\n[bold]Other repeated patterns (not N+1 findings)[/bold]")
    if not findings:
        if n_plus_one:
            console.print("  No N+1 candidates detected.")
        return
    table = Table(header_style="bold")
    table.add_column("Query shape", overflow="fold")
    if not n_plus_one:
        table.add_column("Classification")
    table.add_column("Confidence")
    table.add_column("Requests", justify="right")
    table.add_column("Max exec/req", justify="right")
    table.add_column("Max distinct/req", justify="right")
    if n_plus_one:
        table.add_column("Redundant exec", justify="right")
        table.add_column("Redundant DB ms", justify="right")
        table.add_column("Share DB time", justify="right")
    for pattern in findings:
        row: list[Any] = [escape(_short(pattern.sql, 78))]
        if not n_plus_one:
            row.append(escape(pattern.classification))
        row.extend(
            [
                escape(pattern.confidence),
                str(pattern.occurrences),
                str(pattern.max_executions_per_request),
                str(pattern.max_distinct_bindings_per_request),
            ]
        )
        if n_plus_one:
            row.extend(
                [
                    str(pattern.redundant_executions),
                    _fmt(pattern.redundant_db_time_ms),
                    f"{pattern.share_of_db_time * 100:.1f}%",
                ]
            )
        table.add_row(*row)
    console.print(table)
    for pattern in findings:
        console.print(f"  [bold]{escape(pattern.fingerprint)}[/bold] {escape(pattern.reason)}")
        if pattern.explanation:
            console.print(f"    {escape(pattern.explanation)}")
        if pattern.endpoints:
            console.print(f"    [dim]endpoints: {escape(', '.join(pattern.endpoints))}[/dim]")
        if pattern.sources:
            console.print(f"    [dim]sources: {escape(', '.join(pattern.sources))}[/dim]")
        for item in pattern.evidence[:4]:
            console.print(f"    [dim]- {escape(item)}[/dim]")


def render_runtime_analysis(analysis: RuntimeAnalysis) -> None:
    """Render a runtime analysis for the terminal."""
    console.print(
        f"[bold]Runtime analysis[/bold] {escape(analysis.id)} - capture "
        f"{escape(analysis.capture_id)}"
    )
    console.print(escape(analysis.summary))
    meta: list[str] = [f"service: {analysis.service}", f"environment: {analysis.environment}"]
    if analysis.project:
        meta.insert(0, f"project: {analysis.project}")
    if analysis.git_commit:
        meta.append(f"commit: {analysis.git_commit}")
    if analysis.git_branch:
        meta.append(f"branch: {analysis.git_branch}")
    console.print("[dim]" + escape("  ".join(meta)) + "[/dim]")
    thresholds = analysis.thresholds or {}
    console.print(
        "[dim]"
        + escape(
            f"thresholds: min_repetitions={thresholds.get('min_repetitions')} "
            f"min_distinct_bindings={thresholds.get('min_distinct_bindings')} "
            f"db_time_share={_fmt(analysis.db_time_share_of_request_latency, 3)}"
        )
        + "[/dim]"
    )

    if analysis.endpoints:
        console.print("\n[bold]Observed endpoints[/bold]")
        table = Table(header_style="bold")
        for column in (
            "Operation",
            "Mapping",
            "Requests",
            "Queries/req",
            "DB ms/req",
            "Latency median ms",
            "Latency p95 ms",
            "DB/latency",
            "N+1",
            "Redundant ms",
        ):
            table.add_column(column, overflow="fold")
        for ep in analysis.endpoints:
            sources = ",".join(ep.endpoint_sources) if ep.endpoint_sources else "-"
            table.add_row(
                escape(ep.operation),
                escape(f"{ep.mapping_source} ({sources})"),
                str(ep.request_count),
                f"{ep.queries_per_request:.2f}",
                _fmt(ep.db_time_per_request_ms),
                _fmt(ep.request_latency_median_ms),
                _fmt(ep.request_latency_p95_ms),
                _fmt(ep.db_time_share_of_request_latency),
                str(ep.nplusone_occurrences),
                _fmt(ep.redundant_db_time_ms),
            )
        console.print(table)

    _render_patterns(analysis.nplusone_findings, n_plus_one=True)
    other = [p for p in analysis.repeated_patterns if p.classification != "n_plus_one"]
    if other:
        _render_patterns(other, n_plus_one=False)

    if analysis.query_endpoint_map:
        console.print("\n[bold]Query to endpoint map (observed provenance)[/bold]")
        table = Table(header_style="bold")
        table.add_column("Query shape", overflow="fold")
        table.add_column("Operation")
        table.add_column("Mapping")
        table.add_column("Executions", justify="right")
        table.add_column("DB ms", justify="right")
        usages = analysis.query_endpoint_map
        for usage in usages[:_TOP]:
            sql = next(
                (q.sql for q in analysis.queries if q.fingerprint == usage.fingerprint),
                usage.fingerprint,
            )
            table.add_row(
                escape(_short(sql, 62)),
                escape(usage.operation),
                escape(usage.mapping_source),
                str(usage.executions),
                _fmt(usage.total_db_time_ms),
            )
        console.print(table)
        if len(usages) > _TOP:
            console.print(f"[dim]  showing {_TOP} of {len(usages)} query/endpoint rows; use --format json for all.[/dim]")

    if analysis.requests:
        console.print("\n[bold]Request / database correlation (observed samples)[/bold]")
        table = Table(header_style="bold")
        for column in (
            "Request",
            "Operation",
            "Backend",
            "Queries",
            "DB ms",
            "Duration ms",
            "DB/latency",
            "N+1",
            "Status",
        ):
            table.add_column(column, overflow="fold")
        for req in analysis.requests[:_TOP]:
            status = "error" if req.error else (str(req.status_code) if req.status_code is not None else "ok")
            table.add_row(
                escape(req.request_id),
                escape(req.operation),
                escape(req.backend or "-"),
                str(req.query_count),
                _fmt(req.db_time_ms),
                _fmt(req.duration_ms),
                _fmt(req.db_time_share),
                str(req.nplusone_count),
                escape(status),
            )
        console.print(table)
        if len(analysis.requests) > _TOP:
            console.print(
                f"[dim]  showing {_TOP} of {len(analysis.requests)} requests; use --format json for all.[/dim]"
            )

    if analysis.notes:
        console.print("\n[bold]Notes[/bold]")
        for note in analysis.notes:
            console.print(f"  [dim]- {escape(note)}[/dim]")


def render_runtime_comparison(report: RuntimeComparisonReport) -> None:
    """Render a before/after runtime comparison for the terminal."""
    console.print(
        f"[bold]Runtime comparison[/bold] {escape(report.id)} - "
        f"[bold]{escape(report.verdict)}[/bold]"
    )
    console.print(escape(report.summary))
    meta = [
        f"before: {report.before_label or report.before_capture_id}",
        f"after: {report.after_label or report.after_capture_id}",
        f"min_requests: {report.min_requests}",
        f"latency_threshold: {report.latency_threshold_pct:g}%",
    ]
    console.print("[dim]" + escape("  ".join(meta)) + "[/dim]")
    if not report.endpoints:
        console.print("  No endpoints were observed in either capture.")

    if report.endpoints:
        structure = Table(title="Structure (observed counts)", header_style="bold")
        structure.add_column("Operation", overflow="fold")
        structure.add_column("Mapping")
        structure.add_column("Requests b->a")
        structure.add_column("Queries/req b->a")
        structure.add_column("dQueries/req", justify="right")
        structure.add_column("N+1 b->a")
        structure.add_column("Verdict")
        for item in report.endpoints:
            q_before = _fmt(item.before_queries_per_request, 2) if item.before_queries_per_request is not None else "n/a"
            q_after = _fmt(item.after_queries_per_request, 2) if item.after_queries_per_request is not None else "n/a"
            structure.add_row(
                escape(item.operation),
                escape(item.mapping_source),
                f"{item.before_requests}->{item.after_requests}",
                f"{q_before}->{q_after}",
                _pct(item.queries_per_request_delta_pct),
                f"{item.nplusone_before}->{item.nplusone_after}",
                escape(item.verdict),
            )
        console.print(structure)

        timing = Table(
            title="Timing (descriptive; only compared with sufficient samples)",
            header_style="bold",
        )
        timing.add_column("Operation", overflow="fold")
        timing.add_column("Latency median b->a")
        timing.add_column("dMedian", justify="right")
        timing.add_column("Latency p95 b->a")
        timing.add_column("dP95", justify="right")
        timing.add_column("DB ms/req b->a")
        timing.add_column("dDB/req", justify="right")
        for item in report.endpoints:
            med = (
                f"{_fmt(item.before_latency_median_ms)}->{_fmt(item.after_latency_median_ms)}"
            )
            p95 = f"{_fmt(item.before_latency_p95_ms)}->{_fmt(item.after_latency_p95_ms)}"
            db = (
                f"{_fmt(item.before_db_time_per_request_ms)}->"
                f"{_fmt(item.after_db_time_per_request_ms)}"
            )
            timing.add_row(
                escape(item.operation),
                med,
                _pct(item.latency_delta_pct),
                p95,
                _pct(item.latency_p95_delta_pct),
                db,
                _pct(item.db_time_delta_pct),
            )
        console.print(timing)

        console.print("\n[bold]Endpoint evidence[/bold]")
        for item in report.endpoints:
            console.print(
                f"  [bold]{escape(item.operation)}[/bold] -> [bold]{escape(item.verdict)}[/bold]"
            )
            for line in item.evidence:
                console.print(f"    [dim]- {escape(line)}[/dim]")
            for warning in item.warnings:
                console.print(f"    [yellow]warning:[/yellow] {escape(warning)}")

    if report.warnings:
        console.print("\n[bold]Warnings[/bold]")
        for warning in report.warnings:
            console.print(f"  [yellow]- {escape(warning)}[/yellow]")
    if report.notes:
        console.print("\n[bold]Notes[/bold]")
        for note in report.notes:
            console.print(f"  [dim]- {escape(note)}[/dim]")


@click.group(
    "runtime",
    context_settings={"help_option_names": ["-h", "--help"]},
)
def runtime_group() -> None:
    """Application runtime intelligence: observe queries in requests, detect N+1 patterns and compare captures."""


@runtime_group.command("analyze")
@click.argument("capture", required=False, type=click.Path())
@click.option(
    "--stored",
    "stored_label",
    default=None,
    help="Analyze a capture saved in the local store under LABEL (same as stored:LABEL).",
)
@click.option(
    "--save-label",
    default=None,
    help="Save the capture and its analysis in the local metadata store under LABEL.",
)
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to traceimpact.yml.")
@click.option(
    "--min-repetitions",
    type=click.IntRange(min=2),
    default=None,
    help="Minimum executions of one query shape in a request to be an N+1 candidate (default: runtime.min_repetitions).",
)
@click.option(
    "--min-distinct-bindings",
    type=click.IntRange(min=2),
    default=None,
    help="Minimum distinct bindings in a request for parameter variation (default: runtime.min_distinct_bindings).",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["terminal", "json"]),
    default="terminal",
    show_default=True,
)
@click.option("--output", "-o", default=None, help="Write the JSON analysis to a file.")
def runtime_analyze_cmd(
    capture: Optional[str],
    stored_label: Optional[str],
    save_label: Optional[str],
    config_path: Optional[str],
    min_repetitions: Optional[int],
    min_distinct_bindings: Optional[int],
    fmt: str,
    output: Optional[str],
) -> None:
    """Analyze an application runtime capture for N+1 patterns and query/endpoint correlation.

    CAPTURE is a runtime capture JSON file (written with traceimpact.runtime.write_capture)
    or a stored:LABEL reference. Use --stored LABEL to read a capture previously saved
    with --save-label.
    """
    if capture and stored_label is not None:
        raise ConfigurationError("Pass either a capture path/reference or --stored LABEL, not both.")
    if not capture and stored_label is None:
        raise ConfigurationError(
            "No runtime capture specified.",
            hint="Pass a capture JSON path, stored:LABEL, or --stored LABEL.",
        )
    ref = capture if capture else f"stored:{stored_label}"
    if ref.startswith("stored:") and not ref[len("stored:") :].strip():
        raise ConfigurationError(
            "Empty stored capture label.",
            hint="Use stored:LABEL or --stored LABEL with a non-empty label.",
        )
    config = load_config(config_path)
    runtime_capture = _resolve_capture_ref(config, ref)
    analysis = analyze_capture(
        runtime_capture,
        min_repetitions=(
            min_repetitions if min_repetitions is not None else config.runtime.min_repetitions
        ),
        min_distinct_bindings=(
            min_distinct_bindings
            if min_distinct_bindings is not None
            else config.runtime.min_distinct_bindings
        ),
    )
    if save_label is not None:
        label = save_label.strip()
        if not label:
            raise ConfigurationError("--save-label must not be empty.")
        with open_store(config) as store:
            store.save_runtime_capture(runtime_capture, label=label, analysis=analysis)
        if fmt == "json" and not output:
            # Keep stdout valid JSON for scripts/pipelines; confirmation goes to stderr.
            click.echo(
                f"Saved runtime capture {runtime_capture.id} as label {label}",
                err=True,
            )
        else:
            console.print(
                f"[green]Saved runtime capture[/green] {escape(runtime_capture.id)} "
                f"as label [bold]{escape(label)}[/bold]"
            )

    payload = analysis.model_dump_json(indent=2)
    if output:
        _write_json_output(payload, output, "analysis")
        return
    if fmt == "json":
        print(payload)
        return
    render_runtime_analysis(analysis)


@runtime_group.command("compare")
@click.argument("before", metavar="BEFORE")
@click.argument("after", metavar="AFTER")
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to traceimpact.yml.")
@click.option(
    "--min-requests",
    type=click.IntRange(min=1),
    default=None,
    help="Minimum observed requests on both sides for timing comparisons (default: runtime.min_requests_for_comparison).",
)
@click.option(
    "--fail-on-regression",
    is_flag=True,
    help="Exit with code 10 when the overall verdict is regressed or mixed.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["terminal", "json"]),
    default="terminal",
    show_default=True,
)
@click.option("--output", "-o", default=None, help="Write the JSON comparison report to a file.")
def runtime_compare_cmd(
    before: str,
    after: str,
    config_path: Optional[str],
    min_requests: Optional[int],
    fail_on_regression: bool,
    fmt: str,
    output: Optional[str],
) -> None:
    """Compare BEFORE and AFTER runtime captures endpoint-by-endpoint.

    BEFORE/AFTER are capture JSON files or stored:LABEL references. Structural signals
    (queries per request, N+1 occurrences) are compared from observed counts; request
    latency and DB time are compared only with sufficient samples.
    """
    resolved_before = before.strip()
    resolved_after = after.strip()
    if not resolved_before or not resolved_after:
        raise ConfigurationError("BEFORE and AFTER capture references must not be empty.")
    for ref in (resolved_before, resolved_after):
        if ref.startswith("stored:") and not ref[len("stored:") :].strip():
            raise ConfigurationError(
                "Empty stored capture label in 'stored:' reference.",
                hint="Use stored:LABEL where LABEL is a saved capture label.",
            )
    config = load_config(config_path)
    before_capture = _resolve_capture_ref(config, resolved_before)
    after_capture = _resolve_capture_ref(config, resolved_after)
    report = compare_captures(
        before_capture,
        after_capture,
        min_requests=(
            min_requests if min_requests is not None else config.runtime.min_requests_for_comparison
        ),
        latency_threshold_pct=config.thresholds.latency_pct,
        min_repetitions=config.runtime.min_repetitions,
        min_distinct_bindings=config.runtime.min_distinct_bindings,
        before_label=resolved_before,
        after_label=resolved_after,
    )

    payload = report.model_dump_json(indent=2)
    if output:
        _write_json_output(payload, output, "comparison")
    elif fmt == "json":
        print(payload)
    else:
        render_runtime_comparison(report)

    if fail_on_regression and report.verdict in {"regressed", "mixed"}:
        raise RegressionDetected(
            f"Runtime comparison failed: overall verdict '{report.verdict}' "
            f"({report.summary})"
        )


__all__ = [
    "render_runtime_analysis",
    "render_runtime_comparison",
    "runtime_analyze_cmd",
    "runtime_compare_cmd",
    "runtime_group",
]
