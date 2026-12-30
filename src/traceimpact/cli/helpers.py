"""Shared helpers for CLI commands."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

from rich.console import Console

from traceimpact.adapters.base import RelationStats
from traceimpact.analysis.diagnostics import analyze_plan
from traceimpact.analysis.index_advisor import recommend_indexes
from traceimpact.benchmark.executor import ExecutorOptions
from traceimpact.config import Config, load_config
from traceimpact.errors import ConfigurationError, RegressionDetected, SqlParseError
from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BenchmarkRun
from traceimpact.models.diagnostics import DiagnosticFinding
from traceimpact.models.index import ExistingIndex, IndexReport
from traceimpact.models.query import Query
from traceimpact.models.regression import ComparisonReport
from traceimpact.models.report import AnalysisReport
from traceimpact.reporting.renderers import render_terminal, write_report, to_json
from traceimpact.sql.query_files import load_queries_from_paths, resolve_query_globs
from traceimpact.storage.sqlite_store import SQLiteStore

def _make_console() -> Console:
    stream = sys.stdout
    if hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if getattr(stream, "isatty", lambda: False)():
        return Console()
    # Non-interactive output (CI logs, pipes): plain text, wide layout, no legacy renderer.
    return Console(file=stream, width=160, legacy_windows=False, force_terminal=False)


console = _make_console()


def load_ctx(config_path: Optional[str], *, require_queries: bool = False) -> Config:
    return load_config(config_path)


def open_store(config: Config) -> SQLiteStore:
    return SQLiteStore(config.metadata_path())


def resolve_queries(config: Config, extra: Optional[tuple[str, ...]] = None) -> list[Query]:
    """Resolve benchmark queries from ``--queries`` and/or config globs."""
    patterns: list[str] = list(extra or [])
    if not patterns:
        patterns = list(config.benchmarks.queries)
    if not patterns:
        raise ConfigurationError(
            "No queries configured.",
            hint="Pass --queries path/to/queries.sql or set benchmarks.queries in traceimpact.yml.",
        )
    root = Path(config.project_root) if config.project_root else Path.cwd()
    files = resolve_query_globs(patterns, base_dir=root)
    if not files:
        raise SqlParseError(
            f"No SQL query files matched: {', '.join(patterns)}",
            hint="Check benchmarks.queries in traceimpact.yml or pass --queries.",
        )
    queries = load_queries_from_paths(files, dialect="postgres")
    if not queries:
        raise SqlParseError(f"Query files contained no SQL statements: {', '.join(str(f) for f in files)}")
    return queries


def parse_dataset_sizes(values: tuple[int, ...] | list[int] | None) -> Optional[list[int]]:
    if not values:
        return None
    return [int(v) for v in values]


def make_executor_options(
    config: Config,
    *,
    iterations: Optional[int] = None,
    warmup: Optional[int] = None,
    concurrency: Optional[int] = None,
    capture_plan: bool = True,
    profile: Optional[str] = None,
    cache_mode: Optional[str] = None,
) -> ExecutorOptions:
    """Build executor options, applying a benchmark profile when relevant.

    Precedence: explicit CLI values > profile values > config values. The
    ``standard`` profile keeps configured iterations/warm-up values unless the
    profile was requested explicitly, so advanced configs are not silently
    overwritten.
    """
    from traceimpact.benchmark.profiles import get_profile, normalize_cache_mode

    chosen_profile = profile or config.benchmarks.profile or "standard"
    resolved_profile = get_profile(chosen_profile)
    resolved_iterations = iterations
    resolved_warmup = warmup
    if resolved_profile.name != "standard" or profile is not None:
        if resolved_iterations is None:
            resolved_iterations = resolved_profile.iterations
        if resolved_warmup is None:
            resolved_warmup = resolved_profile.warmup
    if resolved_iterations is None:
        resolved_iterations = config.benchmarks.iterations
    if resolved_warmup is None:
        resolved_warmup = config.benchmarks.warmup
    resolved_cache = normalize_cache_mode(cache_mode if cache_mode is not None else config.benchmarks.cache_mode)
    return ExecutorOptions(
        iterations=resolved_iterations,
        warmup=resolved_warmup,
        concurrency=concurrency if concurrency is not None else config.benchmarks.concurrency,
        capture_plan=capture_plan,
        trim_outliers=resolved_profile.trim_outliers,
        timeout_ms=config.benchmarks.timeout_ms,
        profile=resolved_profile.name,
        cache_mode=resolved_cache,
    )


def relation_stats_from_run(run: BenchmarkRun) -> dict[str, RelationStats]:
    context = run.metadata.get("database_context", {}) if run.metadata else {}
    raw = context.get("relation_stats", {}) if isinstance(context, dict) else {}
    stats: dict[str, RelationStats] = {}
    for table, values in raw.items():
        stats[table] = RelationStats(
            table=table,
            estimated_rows=float(values.get("estimated_rows", 0.0)),
            relation_pages=int(values.get("relation_pages", 0)),
            total_size_bytes=int(values.get("total_size_bytes", 0)),
        )
    return stats


def existing_indexes_from_run(run: BenchmarkRun) -> list[ExistingIndex]:
    context = run.metadata.get("database_context", {}) if run.metadata else {}
    raw = context.get("existing_indexes", []) if isinstance(context, dict) else []
    indexes: list[ExistingIndex] = []
    for item in raw:
        try:
            indexes.append(ExistingIndex.model_validate(item))
        except Exception:
            continue
    return indexes


def diagnostics_for_run(run: BenchmarkRun, config: Config) -> list[DiagnosticFinding]:
    """Run diagnostics for every successful query in a benchmark run."""
    stats = relation_stats_from_run(run)
    findings: list[DiagnosticFinding] = []
    seen: set[tuple[str, str, Optional[str], str]] = set()
    for metrics in run.queries:
        if metrics.error:
            continue
        query_findings: list[DiagnosticFinding] = []
        if metrics.plan is not None:
            query_findings.extend(
                analyze_plan(
                    metrics.plan,
                    sql=metrics.sql,
                    relation_stats=stats,
                    thresholds=config.thresholds,
                )
            )
        else:
            from traceimpact.analysis.diagnostics import analyze_sql

            query_findings.extend(analyze_sql(metrics.sql, thresholds=config.thresholds))
        for finding in query_findings:
            # Parameter sets share the same base query; report each finding once.
            base_query_id = re.sub(r"#\d+$", "", metrics.query_id)
            key = (base_query_id, finding.code, finding.relation, finding.node_path or "")
            if key in seen:
                continue
            seen.add(key)
            finding.evidence.setdefault("query_id", metrics.query_id)
            if metrics.query_name:
                finding.evidence.setdefault("query_name", metrics.query_name)
            findings.append(finding)
    return findings


def index_report_for_run(
    run: BenchmarkRun,
    queries: list[Query],
    config: Config,
    *,
    adapter: Any = None,
    use_hypopg: bool = True,
) -> IndexReport:
    """Build index recommendations from a run's plans and database context."""
    plans = {m.query_id: m.plan for m in run.queries if m.plan is not None}
    params_by_query = {m.query_id: dict(m.params) for m in run.queries}
    existing = existing_indexes_from_run(run)
    report = recommend_indexes(
        queries,
        plans=plans,
        existing_indexes=existing,
        adapter=adapter,
        use_hypopg=use_hypopg and adapter is not None,
        params_by_query=params_by_query,
    )
    # Enrich recommendations with heuristic storage / write overhead.
    stats = relation_stats_from_run(run)
    from traceimpact.benchmark.write_cost import apply_heuristic_write_cost

    for rec in report.recommendations:
        rel = stats.get(rec.table)
        if rel is not None:
            existing_for_table = sum(1 for i in existing if i.table.lower() == rec.table.lower())
            apply_heuristic_write_cost(
                rec,
                table_size_bytes=rel.total_size_bytes,
                row_count=rel.estimated_rows,
                existing_index_count=existing_for_table,
            )
    return report


def build_report(
    *,
    config: Config,
    title: str,
    kind: str,
    run: Optional[BenchmarkRun] = None,
    comparison: Optional[ComparisonReport] = None,
    diagnostics: Optional[list[DiagnosticFinding]] = None,
    index_report: Optional[IndexReport] = None,
) -> AnalysisReport:
    return AnalysisReport(
        id=run.id if run is not None else (comparison.id if comparison is not None else ""),
        kind=kind,
        title=title,
        environment=(run.environment if run else None) or (comparison.environment if comparison else None) or config.project,
        git_commit=(run.git_commit if run else None) or (comparison.git_commit if comparison else None),
        git_branch=(run.git_branch if run else None) or (comparison.git_branch if comparison else None),
        schema_version=run.schema_version if run else None,
        run=run,
        diagnostics=diagnostics or [],
        comparison=comparison,
        index_report=index_report,
    )


def emit_report(
    report: AnalysisReport,
    *,
    fmt: str = "terminal",
    output: Optional[str] = None,
    console_override: Optional[Console] = None,
    quiet: bool = False,
) -> None:
    """Render a report to the terminal or write it to a file/stdout."""
    con = console_override or console
    fmt = (fmt or "terminal").lower()
    if fmt in {"terminal", "table", "rich"}:
        if not quiet:
            render_terminal(report, console=con)
        return
    if fmt == "json" and output is None:
        print(to_json(report))
        return
    if output is None:
        # Default filenames when only a format is requested.
        output = {
            "json": "traceimpact-report.json",
            "md": "traceimpact-report.md",
            "markdown": "traceimpact-report.md",
            "html": "traceimpact-report.html",
        }.get(fmt, f"traceimpact-report.{fmt}")
    path = write_report(report, output, fmt=fmt)
    if not quiet:
        con.print(f"[green]Report written to[/green] {path}")


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, default=str))


def fail_on_threshold(report: ComparisonReport, fail_on: str) -> bool:
    """Return True if the comparison should fail the gate."""
    level = (fail_on or "none").lower()
    if level == "none":
        return False
    if level == "warning":
        return any(f.severity in {"warning", "critical"} for f in report.findings if f.classification in {"regression", "error"})
    if level == "critical":
        return any(f.severity == "critical" for f in report.findings if f.classification in {"regression", "error"})
    return report.verdict == "fail"


def exit_with_gate(report: ComparisonReport, fail_on: str) -> None:
    """Raise :class:`RegressionDetected` when the gate fails."""
    if fail_on_threshold(report, fail_on):
        regressions = [f for f in report.findings if f.classification in {"regression", "error"}]
        worst = ", ".join((f.query_name or f.query_id) for f in regressions[:5])
        raise RegressionDetected(
            f"Performance gate failed ({report.verdict}): {len(regressions)} regression(s) [{worst}] exceed fail_on='{fail_on}'.",
            regressions,
        )


def baseline_label_from_baselines(baselines: dict[str, Baseline], label: Optional[str]) -> Optional[str]:
    if label:
        return label
    for b in baselines.values():
        if b.label:
            return b.label
    return None


__all__ = [
    "build_report",
    "console",
    "diagnostics_for_run",
    "emit_report",
    "existing_indexes_from_run",
    "exit_with_gate",
    "fail_on_threshold",
    "index_report_for_run",
    "make_executor_options",
    "open_store",
    "parse_dataset_sizes",
    "print_json",
    "relation_stats_from_run",
    "resolve_queries",
]
