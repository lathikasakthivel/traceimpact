"""SQL intelligence: parsing, normalisation, fingerprinting and patterns."""

from traceimpact.sql.dependencies import (
    DependencyGraph,
    QueryDependencies,
    SchemaChange,
    extract_dependencies,
    parse_schema_changes,
)
from traceimpact.sql.parser import (
    SqlStatement,
    extract_comment_qid,
    extract_parameter_names,
    fingerprint_sql,
    normalize_sql,
    split_sql_statements,
    to_psycopg_sql,
)
from traceimpact.sql.patterns import analyze_sql_patterns
from traceimpact.sql.query_files import (
    load_queries_from_paths,
    load_query_file,
    parse_query_text,
    resolve_query_globs,
)

__all__ = [
    "DependencyGraph",
    "QueryDependencies",
    "SchemaChange",
    "SqlStatement",
    "analyze_sql_patterns",
    "extract_comment_qid",
    "extract_dependencies",
    "extract_parameter_names",
    "fingerprint_sql",
    "load_queries_from_paths",
    "load_query_file",
    "normalize_sql",
    "parse_query_text",
    "parse_schema_changes",
    "resolve_query_globs",
    "split_sql_statements",
    "to_psycopg_sql",
]
