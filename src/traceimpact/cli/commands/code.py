"""``traceimpact code`` command group: code-to-query attribution."""

from __future__ import annotations

import json
from pathlib import Path

import click
from rich.table import Table

from traceimpact.cli.helpers import console, print_json, resolve_queries
from traceimpact.code_attribution.extractor import extract_queries_from_tree
from traceimpact.code_attribution.mapper import map_queries_to_code
from traceimpact.config import load_config


def _resolve_roots(config, roots: tuple[str, ...]) -> list[Path]:
    base = Path(config.project_root or Path.cwd())
    selected = roots or tuple(config.code.roots)
    resolved: list[Path] = []
    for root in selected:
        p = Path(root)
        if not p.is_absolute():
            p = base / p
        resolved.append(p)
    return resolved


@click.group("code")
def code_group() -> None:
    """Find SQL in application code and link it to benchmarks, plans and baselines."""


@code_group.command("extract")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--root", "roots", multiple=True, type=click.Path(), help="Source root/file (default: code.roots).")
@click.option("--language", "languages", multiple=True, help="Languages to scan (currently: python).")
@click.option("--output", "-o", default=None, help="Write results as JSON.")
@click.option("--json", "as_json", is_flag=True)
def code_extract(config_path, roots, languages, output, as_json) -> None:
    """Extract SQL queries from application source code."""
    config = load_config(config_path)
    extracted = extract_queries_from_tree(
        _resolve_roots(config, roots),
        languages=list(languages) or config.code.languages,
        exclude=config.code.exclude,
    )
    if output:
        Path(output).write_text(
            json.dumps([e.model_dump(mode="json") for e in extracted], indent=2), encoding="utf-8"
        )
    if as_json:
        print_json([e.model_dump(mode="json") for e in extracted])
        return
    if not extracted:
        console.print("[yellow]No SQL queries found in the selected source roots.[/yellow]")
        return
    table = Table(title="Queries found in code", header_style="bold")
    table.add_column("Location")
    table.add_column("Kind")
    table.add_column("ORM")
    table.add_column("QID / Model")
    table.add_column("Fingerprint")
    table.add_column("SQL / description", overflow="fold")
    for item in extracted:
        location = f"{Path(item.source_file).name}:{item.source_line}"
        snippet = " ".join((item.sql or item.description).split())
        if len(snippet) > 90:
            snippet = snippet[:87] + "..."
        table.add_row(
            location,
            item.kind,
            item.orm or "—",
            item.comment_qid or item.model or "—",
            item.fingerprint or "—",
            snippet,
        )
    console.print(table)
    console.print(f"[dim]{len(extracted)} query location(s) found[/dim]")


@code_group.command("map")
@click.option("--config", "config_path", type=click.Path(), default=None)
@click.option("--queries", multiple=True, type=click.Path(), help="Query files/globs (default: benchmarks.queries).")
@click.option("--root", "roots", multiple=True, type=click.Path(), help="Source root/file (default: code.roots).")
@click.option("--json", "as_json", is_flag=True)
def code_map(config_path, queries, roots, as_json) -> None:
    """Map benchmark queries to their locations in application code."""
    config = load_config(config_path)
    query_list = resolve_queries(config, queries or None)
    extracted = extract_queries_from_tree(
        _resolve_roots(config, roots),
        languages=config.code.languages,
        exclude=config.code.exclude,
    )
    links = map_queries_to_code(query_list, extracted)
    if as_json:
        print_json(
            {
                qid: {
                    "query_fingerprint": link.query_fingerprint,
                    "match_type": link.match_type,
                    "locations": [
                        {
                            "file": e.source_file,
                            "line": e.source_line,
                            "function": e.function,
                            "class": e.class_name,
                            "kind": e.kind,
                            "orm": e.orm,
                        }
                        for e in link.extracted
                    ],
                }
                for qid, link in links.items()
            }
        )
        return
    table = Table(title="Query → code map", header_style="bold")
    table.add_column("Query")
    table.add_column("Fingerprint")
    table.add_column("Match")
    table.add_column("Locations", overflow="fold")
    for query in query_list:
        link = links[query.id]
        locations = ", ".join(
            f"{Path(e.source_file).name}:{e.source_line}"
            + (f" ({e.class_name}.{e.function})" if e.class_name and e.function else f" ({e.function})" if e.function else "")
            for e in link.extracted
        ) or "—"
        table.add_row(query.id, query.fingerprint, link.match_type, locations)
    console.print(table)
    mapped = sum(1 for link in links.values() if link.extracted)
    console.print(f"[dim]{mapped}/{len(query_list)} queries mapped to code[/dim]")
