"""Report models aggregating analysis outputs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from planguard.models.benchmark import BenchmarkRun, utcnow
from planguard.models.diagnostics import DiagnosticFinding
from planguard.models.index import IndexReport
from planguard.models.regression import ComparisonReport


class AnalysisReport(BaseModel):
    """Everything PlanGuard learned about a set of queries."""

    id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    kind: str = "analysis"  # analysis | benchmark | comparison | gate | index
    title: str = "PlanGuard Report"
    environment: str = "local"
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    schema_version: Optional[str] = None
    run: Optional[BenchmarkRun] = None
    diagnostics: list[DiagnosticFinding] = Field(default_factory=list)
    comparison: Optional[ComparisonReport] = None
    index_report: Optional[IndexReport] = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    def summary_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {"queries": 0, "diagnostics": len(self.diagnostics)}
        if self.run:
            counts["queries"] = len(self.run.queries)
        for sev in ("critical", "warning", "info"):
            counts[sev] = sum(1 for d in self.diagnostics if d.severity == sev)
        if self.comparison:
            counts["regressions"] = len(self.comparison.regressions())
            counts["improvements"] = len(self.comparison.improvements())
        return counts
