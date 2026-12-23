"""``planguard verify``: counterfactual verification of a candidate fix."""

from __future__ import annotations

import click
from rich.markup import escape
from rich.table import Table

from planguard.cli.helpers import console, open_store, resolve_queries
from planguard.config import load_config
from planguard.errors import RegressionDetected, StorageError
from planguard.impact.verify import verify_fix
from planguard.models.impact import VerificationResult


def render_verification(result: VerificationResult) -> None:
    """Print a verification result to the terminal."""
    console.print(f"[bold]Fix verification[/bold] {result.id} — [bold]{escape(result.verdict)}[/bold]")
    console.print(escape(result.summary))
    meta = [f"isolated: {result.isolated} ({result.isolation_mode})"]
    if result.baseline_label:
        meta.append(f"baseline: {result.baseline_label}")
    if result.fix_candidate_id:
        meta.append(f"candidate: {result.fix_candidate_id}")
    if result.schema_version_before:
        meta.append(f"schema: {result.schema_version_before} → {result.schema_version_after}")
    console.print("[dim]" + escape("  ".join(meta)) + "[/dim]")
    console.print(f"[dim]SQL: {escape(' '.join(result.fix_sql.split()))}[/dim]")

    if result.queries:
        table = Table(title="Measured before/after", header_style="bold")
        table.add_column("Query")
        table.add_column("Class")
        table.add_column("p95 before", justify="right")
        table.add_column("p95 after", justify="right")
        table.add_column("Δ latency", justify="right")
        table.add_column("Δ buffers", justify="right")
        table.add_column("Resolved")
        table.add_column("Score", justify="right")
        for q in result.queries:
            before = f"{q.latency_before_ms:.3f} ms" if q.latency_before_ms is not None else "n/a"
            after = f"{q.latency_after_ms:.3f} ms" if q.latency_after_ms is not None else "n/a"
            table.add_row(
                escape(q.query_id),
                escape(q.classification),
                before,
                after,
                f"{q.latency_change_pct:+.1f}%" if q.latency_change_pct is not None else "n/a",
                f"{q.buffer_read_change_pct:+.1f}%" if q.buffer_read_change_pct is not None else "n/a",
                "yes" if q.resolved else ("introduced" if q.introduced_regression else "no"),
                f"{q.score:.0f}",
            )
        console.print(table)
        for q in result.queries:
            if q.diagnosis_summary:
                console.print(f"  [bold]{escape(q.query_id)}[/bold]: {escape(q.diagnosis_summary)}")
                for evidence in q.evidence[:3]:
                    console.print(f"    - {escape(evidence)}")

    if result.tradeoffs:
        console.print("\n[bold]Trade-offs[/bold]")
        for item in result.tradeoffs:
            console.print("  - " + escape(item))
    if result.notes:
        console.print("\n[bold]Notes[/bold]")
        for item in result.notes:
            console.print("  - " + escape(item))


@click.command("verify")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None)
@click.option("--candidate", "candidate_id", default=None, help="Fix candidate id from 'planguard impact candidates'.")
@click.option("--impact", "impact_id", default=None, help="Impact record id used to select target queries.")
@click.option("--sql", "fix_sql", default=None, help="Inline fix SQL to evaluate.")
@click.option("--file", "fix_file", type=click.Path(), default=None, help="SQL file containing the fix to evaluate.")
@click.option("--query", "query_ids", multiple=True, help="Restrict verification to these query ids (repeatable).")
@click.option("--queries", multiple=True, type=click.Path(), help="Query files/dirs/globs (overrides config).")
@click.option("--baseline", "baseline_label", default=None, help="Baseline label/id to judge resolution against (default: ci.baseline).")
@click.option("--iterations", type=int, default=None)
@click.option("--warmup", type=int, default=None)
@click.option("--concurrency", type=int, default=1, show_default=True, help="Run a concurrent load probe with this many workers (1 = off).")
@click.option("--write-sql", "write_sql", default=None, help="Write statement (e.g. INSERT ...) used to measure index write overhead.")
@click.option("--write-iterations", type=int, default=5, show_default=True)
@click.option("--allow-external", is_flag=True, help="Allow reversible index/ANALYZE fixes on a non-isolated target (dropped afterwards).")
@click.option("--no-save", is_flag=True, help="Do not persist the verification result.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None, help="Write JSON output to a file.")
def verify_cmd(
    config_path,
    db_override,
    candidate_id,
    impact_id,
    fix_sql,
    fix_file,
    query_ids,
    queries,
    baseline_label,
    iterations,
    warmup,
    concurrency,
    write_sql,
    write_iterations,
    allow_external,
    no_save,
    fmt,
    output,
) -> None:
    """Evaluate whether a fix resolves a regression and what it costs (write/storage/concurrency).

    Applies the candidate fix only in an isolated database (or, with
    --allow-external, a reversible index/ANALYZE fix that is dropped afterwards).
    """
    config = load_config(config_path)
    if not (candidate_id or fix_sql or fix_file):
        raise StorageError(
            "No fix specified.",
            hint="Pass --candidate <id>, --sql 'CREATE INDEX ...', or --file path/to/fix.sql.",
        )
    query_list = resolve_queries(config, queries or None)
    with open_store(config) as store:
        if candidate_id and store.get_fix_candidate(candidate_id) is None:
            raise StorageError(
                f"Fix candidate '{candidate_id}' not found.",
                hint="Run 'planguard impact candidates' to list candidate ids.",
            )
        if impact_id and store.get_impact(impact_id) is None:
            raise StorageError(
                f"Impact record '{impact_id}' not found.",
                hint="Run 'planguard impact analyze' or 'planguard impact list'.",
            )
        result = verify_fix(
            config,
            query_list,
            fix_sql=fix_sql,
            fix_file=fix_file,
            fix_candidate_id=candidate_id,
            impact_id=impact_id,
            target_query_ids=list(query_ids) if query_ids else None,
            baseline_label=baseline_label,
            dsn_override=db_override,
            iterations=iterations,
            warmup=warmup,
            concurrency=concurrency,
            write_sql=write_sql,
            write_iterations=write_iterations,
            allow_external=allow_external,
            store=store,
            persist=not no_save,
        )

    if fmt == "json":
        payload = result.model_dump_json(indent=2)
        if output:
            from pathlib import Path

            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
            console.print(f"[green]Verification written to[/green] {target}")
        else:
            print(payload)
    else:
        render_verification(result)

    if result.verdict in {"not_resolved", "worse", "partially_resolved"}:
        raise RegressionDetected(
            f"Fix verification verdict: {result.verdict} — {result.summary}"
        )


__all__ = ["render_verification", "verify_cmd"]
