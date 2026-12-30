"""Index intelligence models."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class ExistingIndex(BaseModel):
    name: str
    table: str
    columns: list[str] = Field(default_factory=list)
    definition: str = ""
    method: str = "btree"
    is_unique: bool = False
    is_primary: bool = False
    predicate: Optional[str] = None
    expressions: list[str] = Field(default_factory=list)


class RedundantIndex(BaseModel):
    redundant: str
    covered_by: str
    table: str
    reason: str


class IndexRecommendation(BaseModel):
    table: str
    columns: list[str]
    method: str = "btree"
    expressions: list[str] = Field(default_factory=list)
    predicate: Optional[str] = None
    reason: str = ""
    benefit: str = "medium"  # high | medium | low
    confidence: float = 0.5
    sql: str = ""
    related_queries: list[str] = Field(default_factory=list)
    estimated_read_improvement_pct: Optional[float] = None
    read_cost_before: Optional[float] = None
    read_cost_after: Optional[float] = None
    hypothetical_tested: bool = False
    write_cost_before_ms: Optional[float] = None
    write_cost_after_ms: Optional[float] = None
    write_overhead_pct: Optional[float] = None
    storage_estimate_mb: Optional[float] = None
    tradeoffs: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class IndexReport(BaseModel):
    recommendations: list[IndexRecommendation] = Field(default_factory=list)
    redundant_indexes: list[RedundantIndex] = Field(default_factory=list)
    existing_indexes: list[ExistingIndex] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
