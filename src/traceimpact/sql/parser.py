"""SQL parsing, statement splitting, normalisation and fingerprinting.

Uses ``sqlglot`` for structural parsing. Fingerprints are stable hashes of a
canonicalised form of the query (literals replaced by placeholders), which is
what links application code, query files, execution plans and baselines.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import sqlglot
from sqlglot import exp

from traceimpact.errors import SqlParseError

DEFAULT_DIALECT = "postgres"

_QID_RE = re.compile(r"/\*\s*(?:traceimpact|planguard):qid=([A-Za-z0-9_\-:.]+)\s*\*/", re.IGNORECASE)
_DIRECTIVE_RE = re.compile(r"^\s*--\s*@?([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(.*?)\s*$")
_DOLLAR_TAG_RE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*\$|\$\$")

# Literal-looking AST nodes whose content must never survive normalisation.
# sqlglot represents PostgreSQL dollar-quoted strings, E'', B'', X'', U&''
# and N'' with dedicated node types rather than exp.Literal.
SQL_LITERAL_NODES = (
    exp.Literal,
    exp.Placeholder,
    exp.Parameter,
    exp.RawString,
    exp.ByteString,
    exp.BitString,
    exp.HexString,
    exp.UnicodeString,
    exp.National,
)


def redact_sql_literal(node: exp.Expression) -> exp.Expression:
    """Replace a literal/placeholder AST node with an anonymous placeholder."""
    if isinstance(node, SQL_LITERAL_NODES):
        return exp.Placeholder()
    return node


@dataclass
class SqlStatement:
    """A single SQL statement extracted from a text blob."""

    sql: str
    raw: str
    start_line: int
    end_line: int
    name: Optional[str] = None
    description: Optional[str] = None
    params: list[dict[str, Any]] = field(default_factory=list)
    tags: dict[str, str] = field(default_factory=dict)
    directives: dict[str, list[str]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Statement splitting
# ---------------------------------------------------------------------------


def split_sql_statements(sql_text: str) -> list[SqlStatement]:
    """Split SQL text into statements, respecting quotes, comments and dollar quotes.

    Returns statements with the raw chunk (including leading comments), the
    executable SQL, line numbers and parsed ``-- key: value`` directives.
    """
    statements: list[SqlStatement] = []
    n = len(sql_text)
    i = 0
    line = 1
    chunk_start = 0
    chunk_start_line = 1
    state = "normal"
    dollar_tag = ""
    block_depth = 0

    def emit(end_index: int, end_line: int) -> None:
        raw = sql_text[chunk_start:end_index]
        if raw.strip():
            stmt = _build_statement(raw, chunk_start_line, end_line)
            if stmt is not None:
                statements.append(stmt)

    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""

        if state == "normal":
            if ch == "-" and nxt == "-":
                state = "line_comment"
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block_comment"
                block_depth = 1
                i += 2
                continue
            if ch == "'":
                state = "single_quote"
                i += 1
                continue
            if ch == '"':
                state = "double_quote"
                i += 1
                continue
            if ch == "$":
                m = _DOLLAR_TAG_RE.match(sql_text, i)
                if m:
                    dollar_tag = m.group(0)
                    state = "dollar_quote"
                    i += len(dollar_tag)
                    continue
            if ch == ";":
                emit(i, line)
                chunk_start = i + 1
                chunk_start_line = line
                i += 1
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue

        if state == "line_comment":
            if ch == "\n":
                line += 1
                state = "normal"
            i += 1
            continue

        if state == "block_comment":
            if ch == "/" and nxt == "*":
                block_depth += 1
                i += 2
                continue
            if ch == "*" and nxt == "/":
                block_depth -= 1
                i += 2
                if block_depth <= 0:
                    state = "normal"
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue

        if state == "single_quote":
            if ch == "\\" and i + 1 < n:
                # Backslash escape (E'...' strings); skip the escaped char.
                if sql_text[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == "'":
                if nxt == "'":
                    i += 2
                    continue
                state = "normal"
            elif ch == "\n":
                line += 1
            i += 1
            continue

        if state == "double_quote":
            if ch == '"':
                if nxt == '"':
                    i += 2
                    continue
                state = "normal"
            elif ch == "\n":
                line += 1
            i += 1
            continue

        if state == "dollar_quote":
            if sql_text.startswith(dollar_tag, i):
                i += len(dollar_tag)
                state = "normal"
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue

    # Trailing statement without a semicolon.
    emit(n, line)
    return statements


def _build_statement(raw: str, start_line: int, end_line: int) -> Optional[SqlStatement]:
    leading_comments: list[str] = []
    sql_lines: list[str] = []
    sql_start_offset: Optional[int] = None
    in_leading = True

    for offset, line_text in enumerate(raw.splitlines()):
        stripped = line_text.strip()
        if in_leading and (not stripped or stripped.startswith("--")):
            if stripped.startswith("--"):
                leading_comments.append(stripped)
            continue
        if in_leading and stripped.startswith("/*"):
            # Block comment before the statement; keep scanning. TraceImpact
            # query-id tags stay attached to the SQL so they can be resolved.
            leading_comments.append(stripped)
            if _QID_RE.search(stripped):
                if sql_start_offset is None:
                    sql_start_offset = offset
                sql_lines.append(line_text)
            if "*/" in stripped:
                continue
        in_leading = False
        if sql_start_offset is None and stripped:
            sql_start_offset = offset
        sql_lines.append(line_text)

    sql = "\n".join(sql_lines).strip()
    if not sql:
        return None

    directives: dict[str, list[str]] = {}
    for comment in leading_comments:
        m = _DIRECTIVE_RE.match(comment)
        if m:
            directives.setdefault(m.group(1).lower(), []).append(m.group(2))

    name = directives.get("name", [None])[0]
    description = directives.get("description", [None])[0]
    tags: dict[str, str] = {}
    for tag in directives.get("tag", []):
        if "=" in tag:
            k, v = tag.split("=", 1)
            tags[k.strip()] = v.strip()
        else:
            tags[tag.strip()] = "true"
    params = _parse_params(directives)

    statement = SqlStatement(
        sql=sql,
        raw=raw,
        start_line=start_line + (sql_start_offset or 0),
        end_line=end_line,
        name=name,
        description=description,
        params=params,
        tags=tags,
        directives=directives,
    )
    return statement


def _parse_params(directives: dict[str, list[str]]) -> list[dict[str, Any]]:
    if "params-json" in directives:
        try:
            data = json.loads(directives["params-json"][0])
        except json.JSONDecodeError as exc:
            raise SqlParseError(f"Invalid -- params-json directive: {exc}") from exc
        if isinstance(data, list):
            return [d if isinstance(d, dict) else {"value": d} for d in data]
        if isinstance(data, dict):
            return [data]
        return [{"value": data}]

    if "params" in directives:
        raw = directives["params"][0]
        if not raw:
            return []
        # Format: key=v1,v2,v3  (multiple keys via -- param-set lines)
        if "=" not in raw:
            return [{"value": _coerce_scalar(v.strip())} for v in raw.split(",") if v.strip()]
        key, values = raw.split("=", 1)
        return [{key.strip(): _coerce_scalar(v.strip())} for v in values.split(",") if v.strip()]

    if "param-set" in directives:
        sets: list[dict[str, Any]] = []
        for line in directives["param-set"]:
            item: dict[str, Any] = {}
            for pair in line.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    item[k.strip()] = _coerce_scalar(v.strip())
            if item:
                sets.append(item)
        return sets

    if "param" in directives:
        # Repeated `-- param: key=value` lines form one parameter set.
        item = {}
        for line in directives["param"]:
            for pair in line.split(","):
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    item[k.strip()] = _coerce_scalar(v.strip())
        return [item] if item else []

    return []


def _coerce_scalar(value: str) -> Any:
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered in {"null", "none"}:
        return None
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    return value


# ---------------------------------------------------------------------------
# Placeholders
# ---------------------------------------------------------------------------


def extract_parameter_names(sql: str) -> list[str]:
    """Return named ``:param`` placeholders outside quotes and comments, in order."""
    names: list[str] = []

    def _collect(segment: str) -> str:
        for m in re.finditer(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)", segment):
            name = m.group(1)
            if name not in names:
                names.append(name)
        return segment

    _map_code_segments(sql, _collect)
    return names


def to_psycopg_sql(sql: str) -> str:
    """Convert ``:name`` placeholders to psycopg2 ``%(name)s`` form.

    Only placeholders outside string literals, comments and ``::`` casts are
    rewritten; every other character is preserved verbatim.
    """
    return _map_code_segments(
        sql, lambda segment: re.sub(r"(?<!:):([A-Za-z_][A-Za-z0-9_]*)", r"%(\1)s", segment)
    )


def _map_code_segments(sql: str, transform) -> str:
    """Apply ``transform`` to code regions, leaving literals/comments untouched."""
    out: list[str] = []
    pos = 0
    for start, end in _scan_code_positions(sql):
        out.append(sql[pos:start])
        out.append(transform(sql[start:end]))
        pos = end
    out.append(sql[pos:])
    return "".join(out)


def _scan_code_positions(sql: str) -> list[tuple[int, int]]:
    """Return (start, end) spans of code (non-quote, non-comment) regions."""
    spans: list[tuple[int, int]] = []
    n = len(sql)
    i = 0
    code_start = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if ch == "-" and nxt == "-":
            if i > code_start:
                spans.append((code_start, i))
            j = sql.find("\n", i)
            i = n if j == -1 else j
            code_start = i
            continue
        if ch == "/" and nxt == "*":
            if i > code_start:
                spans.append((code_start, i))
            j = sql.find("*/", i + 2)
            i = n if j == -1 else j + 2
            code_start = i
            continue
        if ch in {"'", '"'}:
            if i > code_start:
                spans.append((code_start, i))
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                if sql[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            code_start = i
            continue
        if ch == "$":
            m = _DOLLAR_TAG_RE.match(sql, i)
            if m:
                if i > code_start:
                    spans.append((code_start, i))
                tag = m.group(0)
                j = sql.find(tag, m.end())
                i = n if j == -1 else j + len(tag)
                code_start = i
                continue
        i += 1
    if code_start < n:
        spans.append((code_start, n))
    return spans


# ---------------------------------------------------------------------------
# Normalisation & fingerprinting
# ---------------------------------------------------------------------------


def normalize_sql(sql: str, dialect: str = DEFAULT_DIALECT) -> str:
    """Return a canonical form of ``sql`` with all literals replaced by placeholders."""
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except Exception:
        return _fallback_normalize(sql)
    if tree is None:
        return _fallback_normalize(sql)
    try:
        # Literals, named placeholders (:name, %(name)s) and positional
        # placeholders (%s, $1) all canonicalise to the same anonymous marker so
        # the same query written in code, query files and psycopg style shares
        # one fingerprint. Dollar-quoted and byte/bit/unicode strings are
        # dedicated sqlglot nodes and must be redacted too.
        transformed = tree.transform(redact_sql_literal)
        return transformed.sql(dialect=dialect, normalize=True, comments=False)
    except Exception:
        return _fallback_normalize(sql)


def fingerprint_sql(sql: str, dialect: str = DEFAULT_DIALECT) -> str:
    """Stable 16-hex-char fingerprint of a query's normalised structure."""
    normalized = normalize_sql(sql, dialect=dialect)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _fallback_normalize(sql: str) -> str:
    text = re.sub(r"--[^\n]*", " ", sql)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"'(?:''|[^'])*'", "?", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "?", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def extract_comment_qid(sql: str) -> Optional[str]:
    m = _QID_RE.search(sql)
    return m.group(1) if m else None


@contextlib.contextmanager
def quiet_sqlglot():
    """Temporarily silence sqlglot's fallback warnings for unsupported DDL."""
    logger = logging.getLogger("sqlglot")
    previous = logger.disabled
    logger.disabled = True
    try:
        yield
    finally:
        logger.disabled = previous


def parse_sql(sql: str, dialect: str = DEFAULT_DIALECT) -> Optional[exp.Expression]:
    """Parse a single SQL statement, returning ``None`` on failure."""
    try:
        with quiet_sqlglot():
            return sqlglot.parse_one(sql, read=dialect)
    except Exception:
        return None


def validate_sql(sql: str, dialect: str = DEFAULT_DIALECT) -> None:
    """Raise :class:`SqlParseError` if the SQL cannot be parsed."""
    try:
        with quiet_sqlglot():
            sqlglot.parse_one(sql, read=dialect)
    except Exception as exc:
        raise SqlParseError(f"Could not parse SQL: {exc}") from exc
