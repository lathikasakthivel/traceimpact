"""SQL query models."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class Query(BaseModel):
    """A single SQL statement extracted from a file or application code."""

    id: str
    sql: str
    normalized_sql: str = ""
    fingerprint: str = ""
    name: Optional[str] = None
    comment_qid: Optional[str] = None
    source_file: Optional[str] = None
    source_line: Optional[int] = None
    source_language: Optional[str] = None
    params: list[dict[str, Any]] = Field(default_factory=list)
    tags: dict[str, str] = Field(default_factory=dict)
    parameter_names: list[str] = Field(default_factory=list)

    def param_combinations(self) -> list[dict[str, Any]]:
        return self.params or [{}]


class SqlPattern(BaseModel):
    """A structural anti-pattern detected in SQL text."""

    code: str
    severity: str = "warning"
    title: str
    message: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    recommendation: Optional[str] = None


class ExtractedQuery(BaseModel):
    """A query discovered in application source code (code-to-query attribution)."""

    id: str
    sql: Optional[str] = None
    description: str = ""
    source_file: str
    source_line: int
    language: str = "python"
    kind: str = "raw_sql"  # raw_sql | orm_builder | query_comment
    orm: Optional[str] = None
    fingerprint: Optional[str] = None
    comment_qid: Optional[str] = None
    model: Optional[str] = None
    table: Optional[str] = None
    function: Optional[str] = None
    class_name: Optional[str] = None
