"""Code-to-query attribution: find SQL embedded in application source code.

The Python extractor walks the AST and recognises common access patterns:

* raw DB-API execution: ``cursor.execute("SELECT ...")`` / ``conn.execute(...)``
* SQLAlchemy: ``text("SELECT ...")`` and ``session.execute(text(...))``
* Django: ``Model.objects.raw("SELECT ...")`` / ``connection.cursor().execute(...)``
* PlanGuard query tags in SQL comments: ``/* planguard:qid=<id> */``

Each discovered query is linked to its file, line, enclosing function/class and
a fingerprint that matches the SQL fingerprint used for plans and baselines.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Iterable, Optional

from planguard.models.query import ExtractedQuery
from planguard.sql.parser import extract_comment_qid, fingerprint_sql

_SQL_START_RE = re.compile(
    r"^\s*(?:\/\*.*?\*\/\s*)*(?:--[^\n]*\n\s*)*(SELECT|WITH|INSERT|UPDATE|DELETE|MERGE)\b",
    re.IGNORECASE | re.DOTALL,
)
_SQL_KEYWORD_RE = re.compile(
    r"\b(FROM|INTO|SET|VALUES|TABLE|WHERE|JOIN|LIMIT|SELECT|WITH|RETURNING|ON|AS)\b",
    re.IGNORECASE,
)
# Punctuation / literals that are typical of SQL but not of English prose.
_SQL_STRUCTURE_RE = re.compile(r"[*=(),;]|'\w|\"\w|\b\d+\b")
_QID_RE = re.compile(r"planguard:qid=([A-Za-z0-9_\-:.]+)")


class _PythonExtractor(ast.NodeVisitor):
    def __init__(self, source_file: str, source_lines: list[str]) -> None:
        self.source_file = source_file
        self.source_lines = source_lines
        self.results: list[ExtractedQuery] = []
        self._class_stack: list[str] = []
        self._func_stack: list[str] = []
        self._seen: set[tuple[int, str]] = set()

    # -- context -----------------------------------------------------------
    def _context(self) -> tuple[Optional[str], Optional[str]]:
        cls = self._class_stack[-1] if self._class_stack else None
        func = self._func_stack[-1] if self._func_stack else None
        return cls, func

    def _add(
        self,
        node: ast.AST,
        *,
        sql: Optional[str],
        kind: str,
        description: str = "",
        orm: Optional[str] = None,
        model: Optional[str] = None,
        table: Optional[str] = None,
    ) -> None:
        line = getattr(node, "lineno", 0)
        key = (line, sql or description)
        if key in self._seen:
            return
        self._seen.add(key)
        cls, func = self._context()
        comment_qid = extract_comment_qid(sql) if sql else None
        if comment_qid is None:
            comment_qid = self._nearby_qid(line)
        fingerprint = fingerprint_sql(sql) if sql else None
        self.results.append(
            ExtractedQuery(
                id=f"{self.source_file}:{line}",
                sql=sql,
                description=description,
                source_file=self.source_file,
                source_line=line,
                language="python",
                kind=kind,
                orm=orm,
                fingerprint=fingerprint,
                comment_qid=comment_qid,
                model=model,
                table=table,
                function=func,
                class_name=cls,
            )
        )

    def _nearby_qid(self, line: int) -> Optional[str]:
        """Look for a ``# planguard:qid=<id>`` comment on the line or just above."""
        for offset in (0, -1, -2):
            idx = line - 1 + offset
            if 0 <= idx < len(self.source_lines):
                match = _QID_RE.search(self.source_lines[idx])
                if match:
                    return match.group(1)
        return None

    # -- visitors ----------------------------------------------------------
    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._func_stack.append(node.name)
        self.generic_visit(node)
        self._func_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        func_name = _call_name(node.func) or ""
        sql = _first_string_arg(node)
        handled = False

        # cursor.execute(sql), session.execute(text(sql)), connection.execute(...)
        if func_name.endswith(".execute") or func_name == "execute":
            if sql and _looks_like_sql(sql, require_structure=False):
                self._add(node, sql=sql, kind="raw_sql", description=f"{func_name}(...)")
                handled = True
            elif node.args and isinstance(node.args[0], ast.Call) and _call_name(node.args[0].func) in {"text", "sqlalchemy.text"}:
                inner = _first_string_arg(node.args[0])
                if inner and _looks_like_sql(inner, require_structure=False):
                    self._add(node, sql=inner, kind="raw_sql", orm="sqlalchemy", description="execute(text(...))")
                    handled = True

        # SQLAlchemy text("...")
        if func_name in {"text", "sqlalchemy.text"} and sql and _looks_like_sql(sql, require_structure=False):
            self._add(node, sql=sql, kind="raw_sql", orm="sqlalchemy", description="text(...)")
            handled = True

        # Django Model.objects.raw("...")
        if func_name.endswith(".raw") and sql and _looks_like_sql(sql, require_structure=False):
            model = _django_model(node.func)
            self._add(
                node,
                sql=sql,
                kind="raw_sql",
                orm="django",
                model=model,
                table=_camel_to_snake(model) if model else None,
                description="objects.raw(...)",
            )
            handled = True

        # session.query(Model) / select(Model) – record ORM model usage
        if func_name and (func_name.endswith(".query") or func_name in {"select", "sqlalchemy.select"}):
            model = _first_model_arg(node)
            if model:
                table = _camel_to_snake(model) + "s"
                self._add(
                    node,
                    sql=None,
                    kind="orm_builder",
                    orm="sqlalchemy",
                    model=model,
                    table=table,
                    description=f"{func_name}({model})",
                )

        # Generic repository helpers: any call that receives a SQL string literal,
        # e.g. self._fetch("SELECT ..."), repo.query("SELECT ..."), db.all("...").
        if not handled and func_name and sql and _looks_like_sql(sql):
            self._add(node, sql=sql, kind="raw_sql", description=f"{func_name}(...)")

        self.generic_visit(node)


def _call_name(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _first_string_arg(node: ast.Call) -> Optional[str]:
    for arg in node.args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.JoinedStr):
            return None
    for keyword in node.keywords:
        if keyword.arg in {"sql", "statement", "query"} and isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str):
            return keyword.value.value
    return None


def _looks_like_sql(text: str, *, require_structure: bool = True) -> bool:
    if not text or len(text.strip()) < 8:
        return False
    if not _SQL_START_RE.match(text):
        return False
    if not require_structure:
        return True
    # Guard against prose that merely starts with a SQL verb ("Select a plan")
    # when scanning arbitrary helper calls: require SQL-ish structure, either
    # upper-case SQL keywords or SQL punctuation/literals.
    keywords = _SQL_KEYWORD_RE.findall(text)
    if len(keywords) < 2:
        return False
    first_word = text.lstrip().split(None, 1)[0]
    if first_word.isupper() and all(word.isupper() for word in keywords):
        return True
    return bool(_SQL_STRUCTURE_RE.search(text))


def _django_model(func: ast.AST) -> Optional[str]:
    # Model.objects.raw -> Attribute(value=Attribute(value=Name(Model), attr=objects), attr=raw)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        inner = func.value.value
        if isinstance(inner, ast.Name):
            return inner.id
    return None


def _first_model_arg(node: ast.Call) -> Optional[str]:
    for arg in node.args:
        if isinstance(arg, ast.Name):
            return arg.id
        if isinstance(arg, ast.Attribute):
            return arg.attr
    return None


def _camel_to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def extract_queries_from_source(source: str, source_file: str = "<string>") -> list[ExtractedQuery]:
    """Extract SQL queries from Python source code."""
    try:
        tree = ast.parse(source, filename=source_file)
    except SyntaxError:
        return []
    extractor = _PythonExtractor(source_file, source.splitlines())
    extractor.visit(tree)
    return extractor.results


def extract_queries_from_file(path: str | Path) -> list[ExtractedQuery]:
    path = Path(path)
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return extract_queries_from_source(source, source_file=str(path))


def extract_queries_from_tree(
    roots: Iterable[str | Path],
    *,
    languages: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
) -> list[ExtractedQuery]:
    """Walk source roots and extract queries from all supported files."""
    langs = set(languages or ["python"])
    excluded = set(exclude or [".venv", "venv", "node_modules", ".git", "build", "dist", ".planguard"])
    results: list[ExtractedQuery] = []
    seen_files: set[Path] = set()
    for root in roots:
        root_path = Path(root).resolve()
        candidates: list[Path]
        if root_path.is_file():
            candidates = [root_path]
        elif root_path.is_dir():
            candidates = sorted(root_path.rglob("*.py"))
        else:
            continue
        for file in candidates:
            if any(part in excluded for part in file.parts):
                continue
            if file in seen_files:
                continue
            seen_files.add(file)
            if "python" not in langs:
                continue
            results.extend(extract_queries_from_file(file))
    return results
