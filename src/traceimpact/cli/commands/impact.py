"""``traceimpact impact``: persistent change-impact analysis commands."""

from __future__ import annotations

import click
from rich.markup import escape
from rich.table import Table

from traceimpact.cli.helpers import console, open_store, print_json, resolve_queries
from traceimpact.config import load_config
from traceimpact.errors import RegressionDetected, StorageError
from traceimpact.impact.analyzer import analyze_impact
from traceimpact.impact.composition import compose_fix_candidates
from traceimpact.models.impact import CompositionResult, ImpactRecord


def _ref_text(ref) -> str:
    text = ref.file
    if ref.line:
        text += f":{ref.line}"
    if ref.function:
        text += f" ({ref.function})"
    return text


def render_impact(record: ImpactRecord, *, show_sql: bool = True) -> None:
    """Print an impact record to the terminal."""
    console.print(f"[bold]Impact analysis[/bold] {record.id}")
    console.print(escape(record.summary))
    meta = []
    if record.git_branch:
        meta.append(f"branch: {record.git_branch}")
    if record.git_commit:
        meta.append(f"commit: {record.git_commit[:10]}")
    if record.base_ref:
        meta.append(f"base: {record.base_ref}")
    if record.schema_version:
        meta.append(f"schema: {record.previous_schema_version or '∅'} → {record.schema_version}")
    if meta:
        console.print("[dim]" + escape("  ".join(meta)) + "[/dim]")

    if record.changes:
        table = Table(title="Schema changes", header_style="bold")
        table.add_column("Operation")
        table.add_column("Table / index")
        table.add_column("Columns")
        table.add_column("Risk")
        table.add_column("Source")
        table.add_column("Why", overflow="fold")
        for change in record.changes:
            target = change.index or change.table or ""
            if change.index and change.table:
                target = f"{change.table}.{change.index}"
            source = f"{change.file}:{change.line}" if change.file and change.line else (change.file or "")
            table.add_row(
                escape(change.operation),
                escape(target),
                escape(", ".join(change.columns)),
                escape(change.risk),
                escape(source),
                escape(change.reason),
            )
        console.print(table)

    if record.lock_risks:
        ltable = Table(title="DDL lock / rewrite risk", header_style="bold")
        ltable.add_column("Operation")
        ltable.add_column("Target")
        ltable.add_column("Lock mode")
        ltable.add_column("Blocks")
        ltable.add_column("Rewrite")
        ltable.add_column("Risk")
        ltable.add_column("Recommendation", overflow="fold")
        for risk in record.lock_risks:
            target = risk.index or risk.table or ""
            if risk.index and risk.table:
                target = f"{risk.table}.{risk.index}"
            ltable.add_row(
                escape(risk.operation),
                escape(target),
                escape(risk.lock_mode),
                escape(", ".join(risk.blocks)),
                "yes" if risk.rewrite else "no",
                escape(risk.risk),
                escape(risk.recommendation),
            )
        console.print(ltable)
    if record.dynamic_notes:
        for note in record.dynamic_notes:
            console.print(f"[yellow]dynamic SQL:[/yellow] {escape(str(note))}")

    if record.affected_queries:
        qtable = Table(title="Affected queries (priority order)", header_style="bold")
        qtable.add_column("Query")
        qtable.add_column("Priority")
        qtable.add_column("Score", justify="right")
        qtable.add_column("Re-bench")
        qtable.add_column("Why", overflow="fold")
        qtable.add_column("Source")
        for q in record.top_queries(50):
            refs = "; ".join(_ref_text(r) for r in q.source_references[:3])
            qtable.add_row(
                escape(q.query_id),
                escape(q.priority),
                f"{q.priority_score:.0f}",
                "yes" if q.requires_rebenchmark else "no",
                escape("; ".join(q.reasons[:3])),
                escape(refs),
            )
        console.print(qtable)
    else:
        console.print("[dim]No configured queries are affected.[/dim]")
    if record.unaffected_query_ids:
        console.print(f"[dim]Unaffected queries: {escape(', '.join(record.unaffected_query_ids))}[/dim]")

    if record.fix_candidates:
        ctable = Table(title="Fix candidates (hypotheses — verify before trusting)", header_style="bold")
        ctable.add_column("Id")
        ctable.add_column("Kind")
        ctable.add_column("Title", overflow="fold")
        ctable.add_column("Targets")
        ctable.add_column("Risk")
        ctable.add_column("Status")
        for candidate in record.fix_candidates:
            ctable.add_row(
                escape(candidate.id),
                escape(candidate.kind),
                escape(candidate.title),
                escape(", ".join(candidate.target_queries[:6])),
                escape(candidate.risk),
                escape(candidate.status),
            )
        console.print(ctable)
        if show_sql:
            for candidate in record.fix_candidates:
                if candidate.sql:
                    console.print(f"[dim]{escape(candidate.id)}:[/dim] {escape(candidate.sql.strip())}")
    if record.metadata.get("migration_plan", {}).get("notes"):
        for note in record.metadata["migration_plan"]["notes"]:
            console.print(f"[dim]{escape(str(note))}[/dim]")


def _load_record(store, impact_id: str) -> ImpactRecord:
    record = store.latest_impact() if impact_id == "latest" else store.get_impact(impact_id)
    if record is None:
        raise StorageError(
            f"Impact record '{impact_id}' not found.",
            hint="Run 'traceimpact impact analyze' or 'traceimpact impact list'.",
        )
    return record


@click.group("impact")
def impact_group() -> None:
    """Analyse how schema/SQL/code changes affect queries (persistent, version-aware)."""


@impact_group.command("analyze")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--base", "base_ref", default=None, help="Base git ref to compare migrations and changed files against.")
@click.option("--migration", "migration_files", multiple=True, type=click.Path(), help="Changed migration file(s) to analyse (overrides git detection).")
@click.option("--changed-file", "changed_files", multiple=True, help="Explicit changed file path(s) (overrides git detection).")
@click.option("--queries", multiple=True, type=click.Path())
@click.option("--no-code", is_flag=True, help="Skip application-code attribution.")
@click.option("--no-save", is_flag=True, help="Do not persist the impact record.")
@click.option("--format", "fmt", type=click.Choice(["terminal", "json"]), default="terminal", show_default=True)
@click.option("--output", "-o", default=None, help="Write JSON output to a file.")
def impact_analyze_cmd(config_path, base_ref, migration_files, changed_files, queries, no_code, no_save, fmt, output) -> None:
    """Analyse the current change set and persist the impact record."""
    config = load_config(config_path)
    query_list = resolve_queries(config, queries or None)
    with open_store(config) as store:
        record = analyze_impact(
            config,
            query_list,
            changed_files=list(changed_files) if changed_files else None,
            changed_migration_files=list(migration_files) if migration_files else None,
            base_ref=base_ref,
            include_code=not no_code,
            store=store,
            persist=not no_save,
        )
    if fmt == "json":
        payload = record.model_dump_json(indent=2)
        if output:
            from pathlib import Path

            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
            console.print(f"[green]Impact record written to[/green] {target}")
        else:
            print(payload)
        return
    render_impact(record)


@impact_group.command("list")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--schema-version", default=None, help="Filter by schema version.")
@click.option("--json", "as_json", is_flag=True)
def impact_list_cmd(config_path, limit, schema_version, as_json) -> None:
    """List stored impact analyses."""
    config = load_config(config_path)
    with open_store(config) as store:
        rows = store.list_impacts(limit=limit, schema_version=schema_version)
    if as_json:
        print_json(rows)
        return
    if not rows:
        console.print("[dim]No impact analyses stored yet. Run 'traceimpact impact analyze'.[/dim]")
        return
    table = Table(title="Stored impact analyses", header_style="bold")
    table.add_column("Id")
    table.add_column("Created")
    table.add_column("Commit")
    table.add_column("Schema")
    table.add_column("Affected", justify="right")
    table.add_column("Summary", overflow="fold")
    for row in rows:
        table.add_row(
            escape(str(row.get("id"))),
            escape(str(row.get("created_at", ""))[:19]),
            escape(str(row.get("git_commit") or "")[:10]),
            escape(str(row.get("schema_version") or "")),
            str(row.get("affected_count", 0)),
            escape(str(row.get("summary") or "")),
        )
    console.print(table)


@impact_group.command("show")
@click.argument("impact_id")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--no-sql", is_flag=True, help="Hide candidate SQL statements.")
def impact_show_cmd(impact_id, config_path, as_json, no_sql) -> None:
    """Show one impact record (id or 'latest')."""
    config = load_config(config_path)
    with open_store(config) as store:
        record = _load_record(store, impact_id)
    if as_json:
        print_json(record.model_dump(mode="json"))
        return
    render_impact(record, show_sql=not no_sql)


@impact_group.command("candidates")
@click.argument("impact_id", required=False, default="latest")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--json", "as_json", is_flag=True)
def impact_candidates_cmd(impact_id, config_path, as_json) -> None:
    """List fix candidates for an impact record."""
    config = load_config(config_path)
    with open_store(config) as store:
        record = _load_record(store, impact_id)
    candidates = record.fix_candidates
    if as_json:
        print_json([c.model_dump(mode="json") for c in candidates])
        return
    if not candidates:
        console.print("[dim]No fix candidates were generated for this impact record.[/dim]")
        return
    for candidate in candidates:
        console.print(
            f"[bold]{escape(candidate.id)}[/bold] [{escape(candidate.kind)}] {escape(candidate.title)} "
            f"([yellow]{escape(candidate.status)}[/yellow])"
        )
        if candidate.target_queries:
            console.print("  targets: " + escape(", ".join(candidate.target_queries)))
        for line in candidate.rationale:
            console.print("  - " + escape(line))
        if candidate.sql:
            console.print("  sql: " + escape(" ".join(candidate.sql.split())))


def render_composition(result: CompositionResult) -> None:
    """Print a multi-fix composition plan."""
    status = "[green]compatible[/green]" if result.compatible else "[red]incompatible[/red]"
    console.print(f"[bold]Fix composition[/bold] {escape(result.id)} — {status}")
    for interaction in result.interactions:
        console.print("  - " + escape(interaction))
    for note in result.warnings:
        console.print(f"  [yellow]warning:[/yellow] {escape(note)}")
    if result.members:
        table = Table(title="Members", header_style="bold")
        table.add_column("Candidate")
        table.add_column("Kind")
        table.add_column("Title", overflow="fold")
        table.add_column("Creates")
        table.add_column("Drops")
        table.add_column("Analyzes")
        for member in result.members:
            marker = " (redundant)" if member.candidate_id and member.candidate_id in result.redundant_members else ""
            table.add_row(
                escape((member.candidate_id or member.title or "?") + marker),
                escape(member.kind),
                escape(member.title),
                escape(", ".join(member.creates_indexes)),
                escape(", ".join(member.drops_indexes)),
                escape(", ".join(member.analyzes_tables)),
            )
        console.print(table)
    if result.combined_sql:
        console.print("[bold]Combined SQL:[/bold]")
        console.print(escape(result.combined_sql.strip()))


@impact_group.command("compose")
@click.argument("candidate_ids", nargs=-1, required=True)
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--json", "as_json", is_flag=True)
@click.option("--output", "-o", default=None, help="Write JSON output to a file.")
def impact_compose_cmd(candidate_ids, config_path, as_json, output) -> None:
    """Compose multiple fix candidates into one ordered, conflict-checked SQL plan."""
    config = load_config(config_path)
    with open_store(config) as store:
        candidates = []
        for candidate_id in candidate_ids:
            candidate = store.get_fix_candidate(candidate_id)
            if candidate is None:
                raise StorageError(
                    f"Fix candidate '{candidate_id}' not found.",
                    hint="Run 'traceimpact impact candidates' to list candidate ids.",
                )
            candidates.append(candidate)
    result = compose_fix_candidates(candidates)
    if as_json or output:
        payload = result.model_dump_json(indent=2)
        if output:
            from pathlib import Path

            target = Path(output)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(payload + "\n", encoding="utf-8")
            console.print(f"[green]Composition written to[/green] {target}")
        else:
            print(payload)
    else:
        render_composition(result)
    if not result.compatible:
        errors = "; ".join(issue.message for issue in result.errors())
        raise RegressionDetected(f"Fix candidates cannot be composed: {errors}")


@impact_group.command("delete")
@click.argument("impact_id")
@click.option("--config", "config_path", type=click.Path(), default=None)
def impact_delete_cmd(impact_id, config_path) -> None:
    """Delete a stored impact record, its candidates and verifications."""
    config = load_config(config_path)
    with open_store(config) as store:
        deleted = store.delete_impact(impact_id)
    if not deleted:
        raise StorageError(f"Impact record '{impact_id}' not found.")
    console.print(f"[green]Deleted impact record[/green] {escape(impact_id)}")


__all__ = ["impact_group", "render_composition", "render_impact"]
