"""Recover schema changes hidden in dynamic or conditional migration SQL.

Migration files are not always plain DDL. Real-world PostgreSQL projects wrap
statements in ``DO $$ ... IF NOT EXISTS ... THEN CREATE INDEX ... END IF; END $$;``
blocks or build DDL with ``EXECUTE format('... %I ...', ...)``. A naive SQL
parser sees none of that and silently reports "no schema changes".

This module performs a conservative, dependency-free static analysis of:

* ``DO`` blocks with dollar-quoted or single-quoted bodies;
* ``IF`` / ``ELSIF`` / ``CASE WHEN`` guards around DDL (condition text is kept);
* ``EXECUTE '...'`` and ``EXECUTE format('...', literal, ...)`` with literal
  or ``quote_ident('...')`` / ``quote_literal('...')`` arguments;
* top-level ``EXECUTE`` statements.

It never executes SQL and never guesses unknown identifiers: when the SQL
cannot be reconstructed from literals it is reported as *unresolved* so the
caller can surface that limitation instead of claiming full coverage.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

_DO_RE = re.compile(r"\bDO\b", re.IGNORECASE)
_DOLLAR_RE = re.compile(
    r"\$(?P<tag>[A-Za-z_][A-Za-z0-9_]*)?\$(?P<body>.*?)\$(?P=tag)\$",
    re.DOTALL,
)
_DDL_START_RE = re.compile(
    r"\b(?:"
    r"CREATE\s+(?:UNIQUE\s+)?INDEX"
    r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?TABLE"
    r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:MATERIALIZED\s+)?VIEW"
    r"|ALTER\s+TABLE"
    r"|DROP\s+(?:INDEX|TABLE|VIEW|MATERIALIZED\s+VIEW)"
    r"|ANALYZE"
    r"|REINDEX"
    r"|COMMENT\s+ON"
    r"|VACUUM"
    r")\b",
    re.IGNORECASE,
)
_DDL_STATEMENT_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?INDEX|CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?TABLE"
    r"|ALTER\s+TABLE|DROP\s+(?:INDEX|TABLE|VIEW)|ANALYZE|REINDEX|COMMENT\s+ON|VACUUM)\b",
    re.IGNORECASE,
)
_CONDITION_RE = re.compile(
    r"(?is)^\s*(?:BEGIN\s+)*(?:(?:IF|ELSIF|ELSEIF|WHEN)\b(?P<cond>.*?)\bTHEN\b|ELSE\b)",
)
_EXECUTE_RE = re.compile(r"\bEXECUTE\b(?:\s+IMMEDIATE\b)?", re.IGNORECASE)


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _do_body_start(text: str, pos: int) -> int:
    """Position of the body literal after ``DO [LANGUAGE lang]``."""
    pos = _skip_ws(text, pos)
    match = re.match(r"LANGUAGE\s+[A-Za-z_][A-Za-z0-9_]*", text[pos:], re.IGNORECASE)
    if match:
        pos = _skip_ws(text, pos + match.end())
    return pos


def _dollar_body_end(text: str, pos: int) -> Optional[tuple[int, int]]:
    """Return (body_start, body_end) for a dollar-quoted literal at ``pos``."""
    dollar = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", text[pos:])
    if not dollar:
        return None
    tag = dollar.group(0)
    start = pos + len(tag)
    end = text.find(tag, start)
    if end == -1:
        return None
    return start, end


@dataclass
class DynamicStatement:
    """A DDL statement recovered from procedural / dynamic migration SQL."""

    sql: str
    conditional: Optional[str] = None
    dynamic: bool = True
    line_offset: int = 0
    note: str = ""


@dataclass
class DynamicExtraction:
    statements: list[DynamicStatement] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _spaces(text: str) -> str:
    return "".join("\n" if ch == "\n" else " " for ch in text)


def mask_literals(text: str) -> str:
    """Mask string literals, dollar-quoted bodies and comments (keep offsets).

    Double-quoted identifiers stay visible because they are valid SQL. The
    returned string has the same length and newlines as ``text``.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        # line comment
        if ch == "-" and nxt == "-":
            end = text.find("\n", i)
            if end == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (end - i))
            i = end
            continue
        # block comment (nested block comments are rare in migrations)
        if ch == "/" and nxt == "*":
            end = text.find("*/", i + 2)
            end = n if end == -1 else end + 2
            out.append(_spaces(text[i:end]))
            i = end
            continue
        # single-quoted string ('' escape; supports E'...' prefix as \')
        if ch == "'":
            j = i + 1
            while j < n:
                if text[j] == "'":
                    if j + 1 < n and text[j + 1] == "'":
                        j += 2
                        continue
                    j += 1
                    break
                if text[j] == "\\" and i > 0 and text[i - 1] in "Ee":
                    j += 2
                    continue
                j += 1
            out.append(_spaces(text[i:j]))
            i = j
            continue
        # dollar-quoted string
        if ch == "$":
            match = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", text[i:])
            if match:
                tag = match.group(0)
                end = text.find(tag, i + len(tag))
                end = n if end == -1 else end + len(tag)
                out.append(_spaces(text[i:end]))
                i = end
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _split_top_level(text: str) -> list[tuple[str, int]]:
    """Split on semicolons outside quotes/comments/dollar blocks."""
    chunks: list[tuple[str, int]] = []
    masked = mask_literals(text)
    start = 0
    for index, ch in enumerate(masked):
        if ch == ";":
            chunks.append((text[start:index], start))
            start = index + 1
    if text[start:].strip():
        chunks.append((text[start:], start))
    return chunks


def _read_string_literal(text: str, pos: int) -> tuple[Optional[str], int]:
    """Read a SQL string literal at ``pos``. Returns (value, end_pos)."""
    n = len(text)
    if pos + 1 < n and text[pos] in "Ee" and text[pos + 1] == "'":
        pos += 1
    if pos >= n:
        return None, pos
    if text[pos] == "'":
        j = pos + 1
        value: list[str] = []
        while j < n:
            if text[j] == "'":
                if j + 1 < n and text[j + 1] == "'":
                    value.append("'")
                    j += 2
                    continue
                return "".join(value), j + 1
            if text[j] == "\\" and pos > 0 and text[pos - 1] in "Ee" and j + 1 < n:
                value.append(text[j + 1])
                j += 2
                continue
            value.append(text[j])
            j += 1
        return None, pos
    if text[pos] == "$":
        match = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", text[pos:])
        if not match:
            return None, pos
        tag = match.group(0)
        body_start = pos + len(tag)
        end = text.find(tag, body_start)
        if end == -1:
            return None, pos
        return text[body_start:end], end + len(tag)
    return None, pos


def _split_args(text: str) -> list[str]:
    args: list[str] = []
    depth = 0
    start = 0
    masked = mask_literals(text)
    for index, ch in enumerate(masked):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            args.append(text[start:index])
            start = index + 1
    tail = text[start:]
    if tail.strip():
        args.append(tail)
    return [arg.strip() for arg in args]


def _eval_scalar(expr: str) -> Optional[str]:
    expr = expr.strip()
    if not expr:
        return None
    # String literal, optionally cast (::text / ::name)
    literal, end = _read_string_literal(expr, 0)
    if literal is not None:
        rest = expr[end:].strip()
        if not rest or rest.startswith("::"):
            return literal
    # quote_ident('x') / quote_literal('x') / pg_catalog.quote_ident('x')
    match = re.match(r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?(quote_ident|quote_literal)\s*\(", expr, re.IGNORECASE)
    if match:
        open_pos = expr.find("(", match.start())
        depth = 0
        close_pos = -1
        for index in range(open_pos, len(expr)):
            if expr[index] == "(":
                depth += 1
            elif expr[index] == ")":
                depth -= 1
                if depth == 0:
                    close_pos = index
                    break
        if close_pos == -1:
            return None
        if expr[close_pos + 1 :].strip().startswith("::"):
            pass
        elif expr[close_pos + 1 :].strip():
            return None
        inner = _eval_scalar(expr[open_pos + 1 : close_pos])
        if inner is None:
            return None
        if match.group(1).lower() == "quote_ident":
            return '"' + inner.replace('"', '""') + '"'
        return "'" + inner.replace("'", "''") + "'"
    # Plain number
    if re.fullmatch(r"\d+", expr):
        return expr
    return None


def _eval_concat(expr: str) -> Optional[str]:
    parts = _split_on_operator(expr, "||")
    if not parts:
        return None
    values: list[str] = []
    for part in parts:
        value = _eval_scalar(part)
        if value is None:
            return None
        values.append(value)
    return "".join(values)


def _split_on_operator(expr: str, operator: str) -> list[str]:
    masked = mask_literals(expr)
    parts: list[str] = []
    start = 0
    depth = 0
    index = 0
    while index < len(masked):
        ch = masked[index]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and masked.startswith(operator, index):
            parts.append(expr[start:index])
            start = index + len(operator)
            index += len(operator)
            continue
        index += 1
    parts.append(expr[start:])
    return parts


def _eval_format(expr: str) -> Optional[str]:
    match = re.match(r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?format\s*\(", expr, re.IGNORECASE)
    if not match:
        return None
    open_pos = expr.find("(", match.start())
    depth = 0
    close_pos = -1
    for index in range(open_pos, len(expr)):
        if expr[index] == "(":
            depth += 1
        elif expr[index] == ")":
            depth -= 1
            if depth == 0:
                close_pos = index
                break
    if close_pos == -1:
        return None
    trailing = expr[close_pos + 1 :].strip()
    if trailing and not trailing.startswith("::"):
        return None
    args = _split_args(expr[open_pos + 1 : close_pos])
    if not args:
        return None
    template = _eval_scalar(args[0])
    if template is None:
        return None
    values: list[Optional[str]] = [_eval_scalar(arg) for arg in args[1:]]
    out: list[str] = []
    arg_index = 0
    i = 0
    while i < len(template):
        if template[i] == "%" and i + 1 < len(template):
            spec = template[i + 1]
            if spec == "%":
                out.append("%")
                i += 2
                continue
            if spec in "IsL":
                if arg_index >= len(values):
                    return None
                value = values[arg_index]
                arg_index += 1
                if value is None:
                    return None
                if spec == "I":
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", value):
                        out.append(value)
                    else:
                        out.append('"' + value.replace('"', '""') + '"')
                elif spec in "sL":
                    if spec == "L" or not re.fullmatch(r"-?\d+(?:\.\d+)?", value):
                        out.append("'" + value.replace("'", "''") + "'")
                    else:
                        out.append(value)
                i += 2
                continue
            # positional / width specifiers are not evaluated
            return None
        out.append(template[i])
        i += 1
    if arg_index != len(values):
        return None
    return "".join(out)


def _eval_execute_expr(text: str, pos: int) -> tuple[Optional[str], int, str]:
    """Evaluate an EXECUTE argument starting at ``pos``.

    Returns ``(sql_or_none, end_pos, raw_expression)``.
    """
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    start = pos
    # Scan to the end of the expression (top-level semicolon or newline is a
    # safe stop; EXECUTE arguments are single expressions).
    masked = mask_literals(text)
    depth = 0
    end = n
    i = pos
    while i < n:
        ch = masked[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                end = i
                break
        elif depth == 0 and ch == ";":
            end = i
            break
        i += 1
    raw_expr = text[start:end].strip()
    if not raw_expr:
        return None, end, raw_expr
    result = _eval_scalar(raw_expr)
    if result is None:
        result = _eval_concat(raw_expr)
    if result is None:
        result = _eval_format(raw_expr)
    return result, end, raw_expr


def _line_offset(text: str, position: int) -> int:
    return text.count("\n", 0, max(0, position))


_CONDITION_TOKEN_RE = re.compile(r"\b(IF|ELSIF|ELSEIF|WHEN|ELSE)\b", re.IGNORECASE)


def _nearest_condition(chunk: str, position: Optional[int] = None) -> Optional[str]:
    """Return the innermost conditional guard active at ``position``.

    Scans the (literal-masked) chunk for the last ``IF``/``ELSIF``/``WHEN``/
    ``ELSE`` guard before the DDL statement. Nested ``IF ... THEN IF ... THEN``
    blocks therefore report the innermost guard rather than the outermost one.
    """
    masked = mask_literals(chunk)
    end = len(masked) if position is None else max(0, min(position, len(masked)))
    chosen: Optional[re.Match[str]] = None
    for match in _CONDITION_TOKEN_RE.finditer(masked, 0, end):
        token = match.group(1).lower()
        if token == "if":
            prefix = masked[: match.start()].rstrip()
            if re.search(r"\bEND$", prefix, re.IGNORECASE):
                continue
        chosen = match
    if chosen is None:
        return None
    token = chosen.group(1).lower()
    if token == "else":
        return "ELSE"
    # Find the THEN matching this guard (the guard condition itself has no
    # nested blocks; keep it simple and use the first THEN after the token).
    remainder = chunk[chosen.end() :]
    then = re.search(r"\bTHEN\b", mask_literals(remainder), re.IGNORECASE)
    condition = remainder[: then.start()] if then else remainder
    condition = " ".join(condition.split())
    return "IF " + condition if condition else "IF"


def _extract_from_procedural_body(
    body: str,
    base_offset: int,
    *,
    statement_text: str,
    extraction: DynamicExtraction,
) -> None:
    for chunk, offset in _split_top_level(body):
        if not chunk.strip():
            continue
        masked_chunk = mask_literals(chunk)
        # 1. Static DDL placed directly inside the procedural block.
        #    Only consider DDL that starts a statement (after BEGIN/THEN/ELSE/
        #    LOOP or at the start of the chunk) rather than inside an
        #    expression.
        for match in _DDL_START_RE.finditer(masked_chunk):
            prefix = masked_chunk[: match.start()]
            stripped = prefix.rstrip()
            if stripped and not re.search(
                r"\b(?:THEN|ELSE|LOOP|BEGIN|EXCEPTION|DECLARE)\s*$", stripped, re.IGNORECASE
            ):
                # The DDL appears mid-expression (e.g. a function call); skip.
                continue
            raw = chunk[match.start() :].strip()
            raw = raw.rstrip(";").strip()
            if not raw:
                continue
            absolute = base_offset + offset + match.start()
            extraction.statements.append(
                DynamicStatement(
                    sql=raw,
                    conditional=_nearest_condition(chunk, match.start()),
                    dynamic=True,
                    line_offset=_line_offset(statement_text, absolute),
                    note="DDL inside a procedural/conditional block",
                )
            )
        # 2. EXECUTE inside the block.
        for match in _EXECUTE_RE.finditer(masked_chunk):
            expr_start = match.end()
            expr, _end, raw_expr = _eval_execute_expr(chunk, expr_start)
            if expr is None:
                extraction.unresolved.append(
                    f"EXECUTE at line offset {_line_offset(statement_text, base_offset + offset + match.start()) + 1}: "
                    f"{' '.join(raw_expr.split())[:120]}"
                )
                continue
            sql = expr.strip().rstrip(";").strip()
            if not _DDL_STATEMENT_RE.match(sql):
                continue
            extraction.statements.append(
                DynamicStatement(
                    sql=sql,
                    conditional=_nearest_condition(chunk, match.start()),
                    dynamic=True,
                    line_offset=_line_offset(statement_text, base_offset + offset + match.start()),
                    note="EXECUTE inside a procedural/conditional block",
                )
            )


def analyze_dynamic_sql(sql_text: str) -> DynamicExtraction:
    """Recover DDL executed from DO blocks / EXECUTE / conditional wrappers."""
    extraction = DynamicExtraction()
    if not sql_text or not sql_text.strip():
        return extraction
    masked = mask_literals(sql_text)

    # 1. DO blocks (dollar-quoted or single-quoted body).
    for match in _DO_RE.finditer(masked):
        pos = _do_body_start(sql_text, match.end())
        body: Optional[str] = None
        body_start = pos
        if pos < len(sql_text) and sql_text[pos] == "$":
            span = _dollar_body_end(sql_text, pos)
            if span is not None:
                body_start, body_end = span
                body = sql_text[body_start:body_end]
            else:
                body_start, body_end = pos, len(sql_text)
        elif pos < len(sql_text) and (
            sql_text[pos] == "'"
            or (sql_text[pos] in "Ee" and pos + 1 < len(sql_text) and sql_text[pos + 1] == "'")
        ):
            body, body_end = _read_string_literal(sql_text, pos)
        else:
            body_end = pos
        if body is None:
            # A column or identifier named "do" is not a DO block.
            follower = re.match(r"LANGUAGE\b|\$|\'", sql_text[pos:], re.IGNORECASE)
            if follower:
                extraction.unresolved.append(
                    f"DO block at line offset {_line_offset(sql_text, match.start()) + 1}: could not read body"
                )
            continue
        _extract_from_procedural_body(
            body, body_start, statement_text=sql_text, extraction=extraction
        )
        del body_end

    # 2. Top-level EXECUTE statements.
    for match in _EXECUTE_RE.finditer(masked):
        # Only treat it as top-level if we are not inside a DO body handled above.
        inside_do = False
        for do_match in _DO_RE.finditer(masked):
            if do_match.start() >= match.start():
                break
            do_pos = _do_body_start(sql_text, do_match.end())
            if do_pos < len(sql_text) and sql_text[do_pos] == "$":
                span = _dollar_body_end(sql_text, do_pos)
                if span is not None and span[0] <= match.start() <= span[1]:
                    inside_do = True
                    break
            elif do_pos < len(sql_text) and sql_text[do_pos] == "'":
                _body, end = _read_string_literal(sql_text, do_pos)
                if end > match.start() > do_pos:
                    inside_do = True
                    break
        if inside_do:
            continue
        expr, _end, raw_expr = _eval_execute_expr(sql_text, match.end())
        if expr is None:
            extraction.unresolved.append(
                f"EXECUTE at line offset {_line_offset(sql_text, match.start()) + 1}: "
                f"{' '.join(raw_expr.split())[:120]}"
            )
            continue
        sql = expr.strip().rstrip(";").strip()
        if _DDL_STATEMENT_RE.match(sql):
            extraction.statements.append(
                DynamicStatement(
                    sql=sql,
                    conditional=None,
                    dynamic=True,
                    line_offset=_line_offset(sql_text, match.start()),
                    note="top-level EXECUTE",
                )
            )

    # Deduplicate while preserving order.
    seen: set[tuple[str, Optional[str]]] = set()
    unique: list[DynamicStatement] = []
    for item in extraction.statements:
        key = (" ".join(item.sql.lower().split()), item.conditional)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    extraction.statements = unique
    if extraction.statements:
        extraction.notes.append(
            f"Recovered {len(extraction.statements)} DDL statement(s) from dynamic/conditional SQL."
        )
    if extraction.unresolved:
        extraction.notes.append(
            f"{len(extraction.unresolved)} dynamic EXECUTE expression(s) could not be resolved statically."
        )
    return extraction


def extract_dynamic_ddl(sql_text: str) -> list[DynamicStatement]:
    """Convenience wrapper returning only the recovered DDL statements."""
    return analyze_dynamic_sql(sql_text).statements


__all__ = [
    "DynamicExtraction",
    "DynamicStatement",
    "analyze_dynamic_sql",
    "extract_dynamic_ddl",
    "mask_literals",
]
