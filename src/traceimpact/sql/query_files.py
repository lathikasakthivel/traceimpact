"""Load SQL query files into :class:`Query` models."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from traceimpact.errors import SqlParseError
from traceimpact.models.query import Query
from traceimpact.sql.parser import (
    extract_comment_qid,
    extract_parameter_names,
    fingerprint_sql,
    normalize_sql,
    split_sql_statements,
)


def load_query_file(path: str | Path, *, dialect: str = "postgres") -> list[Query]:
    """Parse a ``.sql`` file into one or more :class:`Query` objects.

    Supports TraceImpact directives in leading comments::

        -- name: order_history
        -- params: customer_id=1,50,500
        -- tag: critical
        SELECT ... WHERE customer_id = :customer_id;
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SqlParseError(f"Could not read query file {path}: {exc}") from exc
    return parse_query_text(text, source_file=str(path), dialect=dialect)


def parse_query_text(text: str, *, source_file: Optional[str] = None, dialect: str = "postgres") -> list[Query]:
    statements = split_sql_statements(text)
    queries: list[Query] = []
    seen_names: dict[str, int] = {}

    for index, stmt in enumerate(statements):
        sql = stmt.sql
        normalized = normalize_sql(sql, dialect=dialect)
        fp = fingerprint_sql(sql, dialect=dialect)
        name = stmt.name or f"query_{index + 1}"
        if name in seen_names:
            seen_names[name] += 1
            name = f"{name}_{seen_names[name]}"
        else:
            seen_names[name] = 1
        comment_qid = extract_comment_qid(sql)
        query = Query(
            id=comment_qid or name,
            sql=sql,
            normalized_sql=normalized,
            fingerprint=fp,
            name=name,
            comment_qid=comment_qid,
            source_file=source_file,
            source_line=stmt.start_line,
            params=stmt.params,
            tags=stmt.tags,
            parameter_names=extract_parameter_names(sql),
        )
        queries.append(query)
    return queries


def load_queries_from_paths(
    paths: Iterable[str | Path],
    *,
    dialect: str = "postgres",
) -> list[Query]:
    """Load queries from files or directories (recursively, ``*.sql``)."""
    queries: list[Query] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for sql_file in sorted(path.rglob("*.sql")):
                queries.extend(load_query_file(sql_file, dialect=dialect))
        elif path.is_file():
            queries.extend(load_query_file(path, dialect=dialect))
        else:
            raise SqlParseError(f"Query path not found: {path}")
    return queries


def resolve_query_globs(patterns: Iterable[str], base_dir: Optional[str | Path] = None) -> list[Path]:
    """Expand glob patterns (and plain paths) into a sorted list of files."""
    root = Path(base_dir) if base_dir else Path.cwd()
    files: list[Path] = []
    for pattern in patterns:
        if Path(pattern).is_absolute() and any(ch in pattern for ch in "*?["):
            import glob as _glob

            matches = sorted(Path(p) for p in _glob.glob(pattern, recursive=True))
        elif any(ch in pattern for ch in "*?["):
            matches = sorted(root.glob(pattern))
        else:
            matches = [root / pattern]
        for match in matches:
            if match.is_dir():
                files.extend(sorted(match.rglob("*.sql")))
            elif match.is_file():
                files.append(match)
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique: list[Path] = []
    for f in files:
        key = str(f.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique
