"""``traceimpact migrate``: non-destructive PlanGuard config/state migration."""

from __future__ import annotations

import json

import click

from traceimpact.migration import migrate_legacy


@click.command("migrate")
@click.option("--dir", "directory", type=click.Path(file_okay=False), default=".", show_default=True, help="Project directory containing legacy PlanGuard files.")
@click.option("--dry-run", is_flag=True, help="Report what would be copied without writing anything.")
@click.option("--json", "as_json", is_flag=True, help="Emit the migration report as JSON.")
def migrate_cmd(directory, dry_run, as_json) -> None:
    """Copy legacy PlanGuard config/state to TraceImpact locations without deleting originals."""
    report = migrate_legacy(directory, dry_run=dry_run)
    if as_json:
        click.echo(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return
    if not report.actions:
        click.echo("No legacy PlanGuard config or state found; nothing to migrate.")
        return
    for action in report.actions:
        click.echo(
            f"{action.kind}: {action.status} {action.source} -> {action.destination}"
            + (f" ({action.detail})" if action.detail else "")
        )
    if dry_run:
        click.echo("Dry run: no files were written.")
    elif report.changed:
        click.echo(
            "Migration complete; legacy files were left untouched. "
            "See docs/migration.md for verification and rollback."
        )
    else:
        click.echo("Nothing changed; existing TraceImpact files were preserved.")
