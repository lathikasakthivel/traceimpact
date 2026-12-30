"""``traceimpact scan``: read-only project and PostgreSQL discovery."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.cli.helpers import console, print_json
from traceimpact.discovery import discover_project, mask_dsn, validate_database_url, write_discovered_queries


def render_discovery(result, *, written: Optional[Path] = None) -> None:
    """Print a human-readable discovery report."""
    console.print(f"[bold]TraceImpact scan[/bold] — {result.root}")
    console.print(f"Project: [bold]{escape(result.project_name)}[/bold]")
    if result.frameworks:
        console.print("Frameworks/ORMs: " + ", ".join(escape(f) for f in result.frameworks))
    else:
        console.print("Frameworks/ORMs: [dim]none detected[/dim]")

    table = Table(title="Discovered assets", header_style="bold", show_lines=False)
    table.add_column("Asset")
    table.add_column("Count", justify="right")
    table.add_column("Details")
    table.add_row(
        "Query files",
        str(len(result.query_files)),
        ", ".join(result.relative(p) for p in result.query_files[:6]) + (" …" if len(result.query_files) > 6 else "")
        if result.query_files
        else "[dim]none[/dim]",
    )
    table.add_row("Queries in files", str(result.query_count), "parsed from discovered SQL files")
    table.add_row(
        "SQL in application code",
        str(len(result.embedded_queries)),
        "Python raw SQL / ORM query builders"
        + (" (export with --write-queries)" if result.embedded_queries and not result.query_files else ""),
    )
    table.add_row(
        "Migration directory",
        str(len(result.migration_files)),
        f"{result.relative(result.migration_dir)} ({result.schema_change_count} schema change(s))"
        if result.migration_dir
        else "[dim]none found[/dim]",
    )
    seed_parts = []
    if result.seed_script:
        seed_parts.append(result.relative(result.seed_script))
    if result.seed_sql:
        seed_parts.append(result.relative(result.seed_sql))
    table.add_row("Seed script/SQL", str(len(seed_parts)), ", ".join(seed_parts) or "[dim]none found[/dim]")
    table.add_row(
        "Existing config",
        "1" if result.existing_config else "0",
        result.relative(result.existing_config) if result.existing_config else "[dim]none[/dim]",
    )
    console.print(table)

    if result.database_candidates:
        db_table = Table(title="PostgreSQL candidates", header_style="bold")
        db_table.add_column("Source")
        db_table.add_column("URL (masked)")
        db_table.add_column("Config value")
        db_table.add_column("Note")
        for candidate in result.database_candidates:
            db_table.add_row(
                escape(candidate.source),
                escape(candidate.redacted),
                escape(mask_dsn(candidate.config_value)),
                escape(candidate.note),
            )
        console.print(db_table)
    else:
        console.print("[yellow]No PostgreSQL connection URL discovered.[/yellow]")

    if result.database_probe is not None:
        probe = result.database_probe
        if probe.get("ok"):
            console.print(f"[green]Database probe OK:[/green] {escape(str(probe.get('dsn')))} — {escape(str(probe.get('detail')))}")
        else:
            console.print(f"[yellow]Database probe failed:[/yellow] {escape(str(probe.get('dsn')))} — {escape(str(probe.get('detail')))}")

    for warning in result.warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(warning)}")
    for recommendation in result.recommendations:
        console.print(f"[cyan]Next:[/cyan] {escape(recommendation)}")
    if written is not None:
        console.print(f"[green]Exported discovered queries to[/green] {written}")


@click.command("scan")
@click.option("--dir", "directory", type=click.Path(file_okay=False), default=".", show_default=True, help="Project directory to inspect.")
@click.option("--json", "as_json", is_flag=True, help="Print discovery results as JSON.")
@click.option(
    "--write-queries",
    "write_queries_path",
    type=click.Path(),
    default=None,
    help="Export SQL found in application code to this query file (e.g. queries/discovered.sql).",
)
@click.option("--check-db", is_flag=True, help="Probe the discovered PostgreSQL URL with a read-only connection.")
@click.option("--db", "database_url", default=None, help="Probe this database URL instead of the discovered one.")
def scan_cmd(directory, as_json, write_queries_path, check_db, database_url) -> None:
    """Inspect a project: frameworks, queries, migrations, seed data and PostgreSQL URL.

    Read-only: does not execute application code and does not modify any database.
    """
    if database_url:
        database_url = validate_database_url(database_url, source="--db")
    result = discover_project(directory, check_db=check_db, database_url=database_url)
    written: Optional[Path] = None
    if write_queries_path:
        target = Path(write_queries_path)
        if not target.is_absolute():
            target = result.root / target
        written = write_discovered_queries(result.embedded_queries, target, root=result.root)
        if written is None:
            if as_json:
                pass
            else:
                console.print("[yellow]No raw SQL queries were found in application code to export.[/yellow]")
    if as_json:
        data = result.to_dict()
        data["written_queries"] = result.relative(written) if written is not None else None
        print_json(data)
        return
    render_discovery(result, written=written)


__all__ = ["render_discovery", "scan_cmd"]
