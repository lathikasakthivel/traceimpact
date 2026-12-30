"""Regression detection and performance diagnosis models."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field

from traceimpact.models.plan import PlanDiff


class OperatorAttribution(BaseModel):
    """Attribution of a performance change to a specific plan operator."""

    path: str = ""
    node_type: str = ""
    relation: Optional[str] = None
    index_name: Optional[str] = None
    metric: str = "buffers"  # buffers | time | rows
    before: Optional[float] = None
    after: Optional[float] = None
    change_pct: Optional[float] = None
    contribution_pct: Optional[float] = None
    detail: str = ""


class Diagnosis(BaseModel):
    """Root-cause explanation for an observed performance change."""

    summary: str = ""
    root_cause: str = "unknown"
    # root_cause values: scan_strategy_change | join_strategy_change | buffer_increase |
    #                    row_estimate_error | statistics_stale | index_change |
    #                    latency_only | code_change | plan_change | unknown
    confidence: str = "low"  # low | medium | high
    evidence: list[str] = Field(default_factory=list)
    affected_operators: list[OperatorAttribution] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    factors: dict[str, Any] = Field(default_factory=dict)


class RegressionFinding(BaseModel):
    """Comparison result for a single query."""

    query_id: str
    query_fingerprint: str = ""
    query_name: Optional[str] = None
    classification: str = "unchanged"  # regression | improvement | unchanged | noise | new | missing | error
    severity: str = "none"  # none | info | warning | critical
    score: float = 0.0
    confidence: str = "low"  # low | medium | high
    latency_before_ms: Optional[float] = None
    latency_after_ms: Optional[float] = None
    latency_change_pct: Optional[float] = None
    execution_time_before_ms: Optional[float] = None
    execution_time_after_ms: Optional[float] = None
    execution_time_change_pct: Optional[float] = None
    buffer_read_before: Optional[int] = None
    buffer_read_after: Optional[int] = None
    buffer_read_change_pct: Optional[float] = None
    p_value: Optional[float] = None
    effect_size: Optional[float] = None
    sample_size_before: int = 0
    sample_size_after: int = 0
    cv_before_pct: Optional[float] = None
    cv_after_pct: Optional[float] = None
    latency_change_ci_low_pct: Optional[float] = None
    latency_change_ci_high_pct: Optional[float] = None
    high_variability: bool = False
    insufficient_samples: bool = False
    statistically_significant: bool = False
    statistical_status: str = "not_assessed"  # significant | not_significant | insufficient_samples | not_assessed
    plan_regression: bool = False
    timing_regression: bool = False
    regression_kind: str = "none"  # none | plan | timing | plan_and_timing | error
    notes: list[str] = Field(default_factory=list)
    plan_changed: bool = False
    plan_diff: Optional[PlanDiff] = None
    diagnosis: Optional[Diagnosis] = None
    reasons: list[str] = Field(default_factory=list)
    error: Optional[str] = None


class ComparisonReport(BaseModel):
    """Full comparison between a baseline and a current benchmark run."""

    id: str = ""
    created_at: str = ""
    baseline_label: Optional[str] = None
    environment: Optional[str] = None
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    findings: list[RegressionFinding] = Field(default_factory=list)
    summary: str = ""
    verdict: str = "pass"  # pass | warn | fail
    counts: dict[str, int] = Field(default_factory=dict)
    environment_comparable: Optional[bool] = None
    environment_differences: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def regressions(self) -> list[RegressionFinding]:
        return [f for f in self.findings if f.classification == "regression"]

    def improvements(self) -> list[RegressionFinding]:
        return [f for f in self.findings if f.classification == "improvement"]

    def critical(self) -> list[RegressionFinding]:
        return [f for f in self.findings if f.severity == "critical"]

    def warnings(self) -> list[RegressionFinding]:
        return [f for f in self.findings if f.severity == "warning"]
