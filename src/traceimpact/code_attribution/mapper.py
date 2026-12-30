"""Helpers for tagging SQL with TraceImpact query ids and mapping code to queries."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from traceimpact.code_attribution.extractor import extract_queries_from_tree
from traceimpact.git_utils import changed_files_between, diff_text_between
from traceimpact.models.query import ExtractedQuery, Query

_QID_PATTERN = re.compile(r"/\*\s*(?:traceimpact|planguard):qid=([A-Za-z0-9_\-:.]+)\s*\*/", re.IGNORECASE)


def tag_sql(sql: str, qid: str) -> str:
    """Insert (or replace) a ``/* traceimpact:qid=<id> */`` comment in a SQL statement.

    The tag is placed after any leading line comments so query-file directives
    keep working, and before the first SQL keyword.
    """
    if not re.match(r"^[A-Za-z0-9_\-:.]+$", qid):
        raise ValueError(f"Invalid query id for tagging: {qid!r}")
    existing = _QID_PATTERN.search(sql)
    if existing:
        return _QID_PATTERN.sub(f"/* traceimpact:qid={qid} */", sql, count=1)
    # Keep leading `--` comment lines above the tag.
    lines = sql.splitlines(keepends=True)
    insert_at = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            insert_at = i + 1
        else:
            break
    tag = f"/* traceimpact:qid={qid} */\n"
    lines.insert(insert_at, tag)
    return "".join(lines)


def strip_qid(sql: str) -> str:
    """Remove ``traceimpact:qid`` tags, including a line the tag occupied alone."""
    standalone = re.compile(r"(?m)^[ \t]*" + _QID_PATTERN.pattern + r"[ \t]*(?:\r?\n)?", re.IGNORECASE)
    return _QID_PATTERN.sub("", standalone.sub("", sql))


@dataclass
class QueryCodeLink:
    query_id: str
    query_fingerprint: str
    extracted: list[ExtractedQuery] = field(default_factory=list)
    match_type: str = "none"  # fingerprint | qid | none


def map_queries_to_code(queries: list[Query], extracted: list[ExtractedQuery]) -> dict[str, QueryCodeLink]:
    """Link benchmark queries to application code locations.

    Matching order: explicit ``traceimpact:qid`` tag, then SQL fingerprint.
    """
    by_qid: dict[str, list[ExtractedQuery]] = {}
    by_fingerprint: dict[str, list[ExtractedQuery]] = {}
    for item in extracted:
        if item.comment_qid:
            by_qid.setdefault(item.comment_qid, []).append(item)
        if item.fingerprint:
            by_fingerprint.setdefault(item.fingerprint, []).append(item)

    links: dict[str, QueryCodeLink] = {}
    for query in queries:
        link = QueryCodeLink(query_id=query.id, query_fingerprint=query.fingerprint)
        if query.comment_qid and query.comment_qid in by_qid:
            link.extracted = list(by_qid[query.comment_qid])
            link.match_type = "qid"
        elif query.id in by_qid:
            link.extracted = list(by_qid[query.id])
            link.match_type = "qid"
        elif query.fingerprint in by_fingerprint:
            link.extracted = list(by_fingerprint[query.fingerprint])
            link.match_type = "fingerprint"
        links[query.id] = link
    return links


def extract_code_queries(
    roots: Iterable[str | Path],
    *,
    languages: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
) -> list[ExtractedQuery]:
    return extract_queries_from_tree(roots, languages=languages, exclude=exclude)


# ---------------------------------------------------------------------------
# Git diff attribution
# ---------------------------------------------------------------------------

_ADDED_LINE_RE = re.compile(r"^\+(?!\+\+)(.*)$")


@dataclass
class ChangedFile:
    path: str
    added_lines: list[str] = field(default_factory=list)
    removed_lines: list[str] = field(default_factory=list)


def parse_unified_diff(diff_text: str) -> dict[str, ChangedFile]:
    """Parse a unified diff into changed files with added/removed lines."""
    files: dict[str, ChangedFile] = {}
    current: Optional[ChangedFile] = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            parts = line.split(" b/")
            path = parts[-1] if len(parts) > 1 else line
            current = ChangedFile(path=path)
            files[path] = current
        elif line.startswith("+++ b/"):
            path = line[6:]
            if current is None or current.path != path:
                current = ChangedFile(path=path)
                files[path] = current
        elif line.startswith("--- "):
            continue
        elif current is not None:
            if line.startswith("+") and not line.startswith("+++"):
                current.added_lines.append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                current.removed_lines.append(line[1:])
    return files


@dataclass
class AttributionResult:
    changed_files: list[str]
    query_changes: dict[str, list[str]]  # query_id -> list of changed file paths
    file_changes: dict[str, ChangedFile]


def attribute_changes(
    links: dict[str, QueryCodeLink],
    *,
    changed: Optional[list[str]] = None,
    base: Optional[str] = None,
    head: str = "HEAD",
    project_root: Optional[str] = None,
) -> AttributionResult:
    """Attribute changed files (from git diff or an explicit list) to queries."""
    file_changes: dict[str, ChangedFile] = {}
    files = list(changed or [])
    if base:
        diff = diff_text_between(base, head, cwd=project_root)
        file_changes = parse_unified_diff(diff)
        files.extend(file_changes.keys())
        files.extend(changed_files_between(base, head, cwd=project_root))
    files = list(dict.fromkeys(files))
    normalized = {_normalize_path(f, project_root) for f in files}

    query_changes: dict[str, list[str]] = {}
    for query_id, link in links.items():
        matched: list[str] = []
        for item in link.extracted:
            if _normalize_path(item.source_file, project_root) in normalized:
                matched.append(item.source_file)
        if matched:
            query_changes[query_id] = sorted(set(matched))
    return AttributionResult(changed_files=files, query_changes=query_changes, file_changes=file_changes)


def _normalize_path(path: str, project_root: Optional[str]) -> str:
    p = Path(path)
    try:
        if project_root:
            p = p.resolve().relative_to(Path(project_root).resolve())
    except (ValueError, OSError):
        pass
    return p.as_posix().lstrip("./")
