"""Report renderers: JSON, Markdown, HTML (Jinja2) and terminal (rich)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from traceimpact.models.report import AnalysisReport

TEMPLATE_DIR = Path(__file__).parent / "templates"


def to_json(report: AnalysisReport, *, indent: int = 2) -> str:
    """Serialise a report to pretty JSON."""
    return report.model_dump_json(indent=indent, exclude_none=False)


def _env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def render_markdown(report: AnalysisReport) -> str:
    template = _env().get_template("report.md")
    return template.render(report=report, counts=report.summary_counts())


def render_html(report: AnalysisReport) -> str:
    template = _env().get_template("report.html")
    return template.render(report=report, counts=report.summary_counts())


def write_report(report: AnalysisReport, path: str | Path, *, fmt: Optional[str] = None) -> Path:
    """Render and write a report; format inferred from the file extension."""
    target = Path(path)
    fmt = (fmt or target.suffix.lstrip(".") or "json").lower()
    if fmt in {"json"}:
        content = to_json(report)
    elif fmt in {"md", "markdown"}:
        content = render_markdown(report)
    elif fmt in {"html", "htm"}:
        content = render_html(report)
    elif fmt in {"txt", "text"}:
        content = render_markdown(report)
    else:
        raise ValueError(f"Unsupported report format: {fmt}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# Terminal rendering
# ---------------------------------------------------------------------------

_SEVERITY_STYLE = {
    "critical": "bold red",
    "warning": "yellow",
    "info": "cyan",
    "none": "dim",
}
_CLASS_STYLE = {
    "regression": "bold red",
    "improvement": "green",
    "unchanged": "dim",
    "noise": "dim",
    "new": "cyan",
    "missing": "yellow",
    "error": "bold red",
}


def render_terminal(report: AnalysisReport, *, console: Optional[Console] = None) -> None:
    """Print a rich terminal summary of the report."""
    console = console or Console()
    counts = report.summary_counts()

    header = Text(report.title, style="bold")
    sub = Text(
        f"environment: {report.environment}"
        + (f"  commit: {report.git_commit[:8]}" if report.git_commit else "")
        + (f"  branch: {report.git_branch}" if report.git_branch else ""),
        style="dim",
    )
    console.print(Panel.fit(Text.assemble(header, "\n", sub), border_style="blue"))

    # ---- summary line ------------------------------------------------------
    summary_parts = [f"[bold]{counts.get('queries', 0)}[/bold] queries", f"[bold]{counts['diagnostics']}[/bold] diagnostics"]
    for sev in ("critical", "warning", "info"):
        if counts.get(sev):
            summary_parts.append(f"[{_SEVERITY_STYLE[sev]}]{counts[sev]} {sev}[/]")
    if report.comparison:
        summary_parts.append(f"[bold]{counts.get('regressions', 0)}[/bold] regressions")
        summary_parts.append(f"[green]{counts.get('improvements', 0)} improvements[/green]")
    console.print(" • ".join(summary_parts))

    # ---- comparison --------------------------------------------------------
    if report.comparison is not None:
        comp = report.comparison
        verdict_style = {"pass": "bold green", "warn": "bold yellow", "fail": "bold red"}.get(comp.verdict, "bold")
        console.print()
        console.print(
            f"[{verdict_style}]Verdict: {comp.verdict.upper()}[/]  [dim](baseline: {comp.baseline_label or 'latest'})[/]"
        )
        table = Table(title="Regression comparison", show_lines=False, header_style="bold")
        table.add_column("Query", overflow="fold")
        table.add_column("Class")
        table.add_column("Severity")
        table.add_column("p95 before", justify="right")
        table.add_column("p95 after", justify="right")
        table.add_column("Δ latency", justify="right")
        table.add_column("Δ buffers", justify="right")
        table.add_column("Score", justify="right")
        table.add_column("Confidence")
        for f in comp.findings:
            cls_style = _CLASS_STYLE.get(f.classification, "white")
            sev_style = _SEVERITY_STYLE.get(f.severity, "white")
            lat = f"{f.latency_change_pct:+.1f}%" if f.latency_change_pct is not None else "—"
            if f.buffer_read_change_pct is not None:
                buf = f"{f.buffer_read_change_pct:+.1f}%"
            elif f.buffer_read_before is not None and f.buffer_read_after is not None:
                if f.buffer_read_before == f.buffer_read_after:
                    buf = "0.0%"
                else:
                    buf = f"{f.buffer_read_before:,} → {f.buffer_read_after:,}"
            else:
                buf = "—"
            table.add_row(
                f.query_name or f.query_id,
                Text(f.classification, style=cls_style),
                Text(f.severity, style=sev_style),
                f"{f.latency_before_ms:.2f} ms" if f.latency_before_ms is not None else "—",
                f"{f.latency_after_ms:.2f} ms" if f.latency_after_ms is not None else "—",
                lat,
                buf,
                f"{f.score:.0f}",
                f.confidence,
            )
        console.print(table)
        if comp.environment_comparable is False:
            console.print(
                "[yellow]Environment differs from baseline:[/yellow] timing deltas may not be comparable."
            )
            for difference in comp.environment_differences:
                console.print(f"  - {escape(difference)}")
        for note in comp.notes:
            console.print(f"[dim]note: {escape(note)}[/dim]")

        for f in comp.findings:
            if f.classification in {"regression", "improvement"} and f.diagnosis is not None:
                style = "red" if f.classification == "regression" else "green"
                lines = [f"[bold]{f.query_name or f.query_id}[/bold] — {f.diagnosis.summary}"]
                for reason in f.reasons:
                    lines.append(f"  • {reason}")
                for suggestion in f.diagnosis.suggestions:
                    lines.append(f"  [dim]→ {suggestion}[/dim]")
                console.print(Panel("\n".join(lines), border_style=style, title=f.classification))

    # ---- query performance -------------------------------------------------
    if report.run is not None and report.run.queries:
        console.print()
        table = Table(title="Query performance", header_style="bold")
        table.add_column("Query", overflow="fold")
        table.add_column("p50", justify="right")
        table.add_column("p95", justify="right")
        table.add_column("p99", justify="right")
        table.add_column("Exec time", justify="right")
        table.add_column("Buffers (read/hit)", justify="right")
        table.add_column("Samples", justify="right")
        for q in report.run.queries:
            if q.error:
                table.add_row(q.query_name or q.query_id, "—", "—", "—", "—", "—", "error")
                continue
            buf = f"{q.buffers.total_reads:,} / {q.buffers.total_hits:,}" if q.buffers else "—"
            exec_ms = f"{q.execution_time_ms:.2f} ms" if q.execution_time_ms is not None else "—"
            table.add_row(
                q.query_name or q.query_id,
                f"{q.stats.p50_ms:.2f} ms",
                f"{q.stats.p95_ms:.2f} ms",
                f"{q.stats.p99_ms:.2f} ms",
                exec_ms,
                buf,
                str(q.stats.count),
            )
        console.print(table)

    # ---- diagnostics -------------------------------------------------------
    if report.diagnostics:
        console.print()
        table = Table(title="Diagnostics", header_style="bold")
        table.add_column("Severity")
        table.add_column("Code")
        table.add_column("Title", overflow="fold")
        table.add_column("Object")
        table.add_column("Recommendation", overflow="fold")
        for d in report.diagnostics:
            table.add_row(
                Text(d.severity, style=_SEVERITY_STYLE.get(d.severity, "white")),
                d.code,
                d.title,
                d.relation or "—",
                d.recommendation or "—",
            )
        console.print(table)

    # ---- index recommendations --------------------------------------------
    if report.index_report is not None and report.index_report.recommendations:
        console.print()
        table = Table(title="Index recommendations", header_style="bold")
        table.add_column("Benefit")
        table.add_column("Confidence", justify="right")
        table.add_column("SQL", overflow="fold")
        table.add_column("Reason", overflow="fold")
        for rec in report.index_report.recommendations:
            table.add_row(rec.benefit, f"{rec.confidence:.2f}", rec.sql, rec.reason)
        console.print(table)
        for rec in report.index_report.recommendations:
            if rec.hypothetical_tested and rec.estimated_read_improvement_pct is not None:
                console.print(
                    f"  [dim]HypoPG: {rec.sql} → read-cost change {rec.estimated_read_improvement_pct:+.1f}%[/dim]"
                )
