"""Diagnostic finding models."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field


class DiagnosticFinding(BaseModel):
    """A single actionable finding produced by the diagnostics engine."""

    code: str
    severity: str = "warning"  # info | warning | critical
    category: str = "plan"  # plan | sql | statistics | schema
    title: str
    message: str
    node_path: Optional[str] = None
    relation: Optional[str] = None
    index_name: Optional[str] = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    recommendation: Optional[str] = None
    confidence: float = 1.0
