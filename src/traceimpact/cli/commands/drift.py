"""``traceimpact drift``: compare migration expectations with a live schema."""

from __future__ import annotations

from pathlib import Path

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.cli.helpers import console
from traceimpact.config import load_config
from traceimpact.errors import RegressionDetected
from traceimpact.impact.drift import detect_schema_drift
from traceimpact.models.impact import SchemaDriftReport


def render_drift(report: SchemaDriftReport) -> None:
    """Print a schema drift report to the terminal."""
    status = "[red]drift detected[/red]" if report.drifted else "[green]in sync[/green]"
    console.print(f"[bold]Schema drift[/bold] {report.id} — {status}")
    console.print(escape(report.summary))
    meta: list[str] = []
    if report.migrations_dir:
        meta.append(f"migrations: {report.migrations_dir}")
    if report.live_database:
        meta.append(f"target: {report.live_database}")
    if report.server_version:
        meta.append(f"server: {report.server_version}")
    if report.migrations_schema_version:
        meta.append(
            f"schema: migrations {report.migrations_schema_version} vs live {report.live_schema_version}"
        )
    if meta:
        console.print("[dim]" + escape("  ".join(meta)) + "[/dim]")

    if report.items:
        table = Table(title="Differences (expected migrations vs target)", header_style="bold")
        table.add_column("Direction")
        table.add_column("Object")
        table.add_column("Detail")
        table.add_column("Risk")
        table.add_column("Why", overflow="fold")
        for item in report.items:
            if item.index:
                obj = f"index {item.index}"
                if item.table:
                    obj += f" on {item.table}"
            elif item.column:
                obj = f"{item.table}.{item.column}"
            elif item.constraint:
                obj = f"constraint {item.constraint} on {item.table}"
            else:
                obj = item.table or ""
            detail_parts = []
            if item.operation == "column_type_changed":
                detail_parts.append(f"{item.expected} → {item.actual}")
            elif item.actual:
                detail_parts.append(str(item.actual))
            elif item.expected:
                detail_parts.append(str(item.expected))
            table.add_row(
                escape(item.direction),
                escape(obj),
                escape("; ".join(detail_parts)[:160]),
                escape(item.risk),
                escape(item.reason),
            )
        console.print(table)
    if report.notes:
        for note in report.notes:
            console.print(f"[dim]{escape(str(note))}[/dim]")


@click.command("drift")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--db", "db_override", default=None, help="Target PostgreSQL URL (defaults to config/env).")
@click.option("--migration", "migration_files", multiple=True, type=click.Path(), help="Migration file(s) to compare (defaults to benchmarks.migrations_dir).")
@click.option("--schema", "schemas", multiple=True, help="Schema name(s) to introspect (default: current_schema()).")
@click.option("--replay", is_flag=True, help="Apply migrations in an isolated database and introspect that instead of the target.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None, help="Write JSON output to a file.")
@click.option("--no-fail", is_flag=True, help="Exit 0 even when drift is detected.")
def drift_cmd(config_path, db_override, migration_files, schemas, replay, fmt, output, no_fail) -> None:
    """Detect drift between migration-defined and live database schemas.

    With --replay, migrations are applied in an isolated scratch/docker
    database (never on the target) and the replayed schema is introspected.
    """
    config = load_config(config_path)
    report = detect_schema_drift(
        config,
        dsn_override=db_override,
        migration_files_explicit=list(migration_files) if migration_files else None,
        schemas=list(schemas) if schemas else None,
        replay=replay,
    )
    if fmt == "json" or output:
        payload = report.model_dump_json(indent=2)
        if output:
            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
            console.print(f"[green]Drift report written to[/green] {target}")
        elif fmt == "json":
            print(payload)
    if fmt != "json" and not output:
        render_drift(report)
    if report.drifted and not no_fail:
        raise RegressionDetected(
            f"Schema drift detected: {len(report.items)} difference(s) between migrations and target."
        )


__all__ = ["drift_cmd", "render_drift"]
