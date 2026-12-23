"""Change-impact and counterfactual verification models.

These models are the persistent, version-aware record of how a code / SQL /
migration change propagates to queries and plans, which fixes are worth testing,
and what actually happened when a fix was evaluated against a real database.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from planguard.models.benchmark import utcnow


class SourceReference(BaseModel):
    """A concrete location in application code or SQL files."""

    file: str
    line: Optional[int] = None
    end_line: Optional[int] = None
    function: Optional[str] = None
    class_name: Optional[str] = None
    kind: str = "query_file"  # query_file | raw_sql | orm_builder | query_comment
    orm: Optional[str] = None
    match_type: str = "source"  # source | qid | fingerprint | changed_file
    note: str = ""


class ImpactChange(BaseModel):
    """One schema / migration change with risk assessment."""

    operation: str
    table: Optional[str] = None
    columns: list[str] = Field(default_factory=list)
    index: Optional[str] = None
    index_columns: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    file: Optional[str] = None
    line: Optional[int] = None
    raw: str = ""
    risk: str = "medium"  # low | medium | high | critical
    risk_score: float = 0.0
    reason: str = ""
    details: dict[str, Any] = Field(default_factory=dict)
    prior_definition: Optional[str] = None


class QueryImpact(BaseModel):
    """Why a specific query is affected by a change, and how urgently."""

    query_id: str
    query_name: Optional[str] = None
    query_fingerprint: str = ""
    sql: str = ""
    priority: str = "low"  # critical | high | medium | low
    priority_score: float = 0.0
    requires_rebenchmark: bool = True
    affected_tables: list[str] = Field(default_factory=list)
    affected_columns: list[str] = Field(default_factory=list)
    affected_indexes: list[str] = Field(default_factory=list)
    affected_constraints: list[str] = Field(default_factory=list)
    operations: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    source_references: list[SourceReference] = Field(default_factory=list)
    migration_files: list[str] = Field(default_factory=list)
    changed_query_file: bool = False
    changed_code_files: list[str] = Field(default_factory=list)
    tags: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class FixCandidate(BaseModel):
    """A candidate fix worth testing against the change (not yet verified)."""

    id: str = ""
    kind: str = "create_index"  # restore_index | create_index | analyze | statistics | query_rewrite | migration | other
    title: str = ""
    description: str = ""
    sql: Optional[str] = None
    migration_file: Optional[str] = None
    target_queries: list[str] = Field(default_factory=list)
    expected_effect: str = ""
    risk: str = "low"  # low | medium | high
    requires_isolation: bool = True
    rationale: list[str] = Field(default_factory=list)
    source: str = ""
    status: str = "proposed"  # proposed | verified_resolved | verified_partially_resolved | verified_not_resolved | verified_worse | inconclusive
    verification_id: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ImpactRecord(BaseModel):
    """Persistent impact analysis for one change set / schema version."""

    id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    project: str = "planguard"
    environment: Optional[str] = None
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    base_ref: Optional[str] = None
    head_ref: Optional[str] = None
    schema_version: str = ""
    previous_schema_version: Optional[str] = None
    config_hash: Optional[str] = None
    migration_files: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    changes: list[ImpactChange] = Field(default_factory=list)
    affected_queries: list[QueryImpact] = Field(default_factory=list)
    unaffected_query_ids: list[str] = Field(default_factory=list)
    changed_sql_queries: list[str] = Field(default_factory=list)
    fix_candidates: list[FixCandidate] = Field(default_factory=list)
    code_attribution: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""
    counts: dict[str, int] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def top_queries(self, limit: int = 10) -> list[QueryImpact]:
        return sorted(self.affected_queries, key=lambda q: q.priority_score, reverse=True)[:limit]

    def affected_query_ids(self) -> list[str]:
        return [q.query_id for q in self.affected_queries]


class VerificationQueryResult(BaseModel):
    """Before/after measurement for one query when evaluating a fix."""

    query_id: str
    query_name: Optional[str] = None
    classification: str = "unchanged"  # regression | improvement | unchanged | noise | new | error
    severity: str = "none"
    resolved: bool = False
    introduced_regression: bool = False
    score: float = 0.0
    confidence: str = "low"
    latency_before_ms: Optional[float] = None
    latency_after_ms: Optional[float] = None
    latency_change_pct: Optional[float] = None
    execution_time_before_ms: Optional[float] = None
    execution_time_after_ms: Optional[float] = None
    buffer_read_before: Optional[int] = None
    buffer_read_after: Optional[int] = None
    buffer_read_change_pct: Optional[float] = None
    plan_changed: bool = False
    p_value: Optional[float] = None
    effect_size: Optional[float] = None
    diagnosis_summary: str = ""
    diagnosis_root_cause: str = "unknown"
    evidence: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    error: Optional[str] = None


class WriteCostResult(BaseModel):
    measured: bool = False
    write_sql: Optional[str] = None
    before_ms: Optional[float] = None
    after_ms: Optional[float] = None
    overhead_pct: Optional[float] = None
    notes: list[str] = Field(default_factory=list)


class StorageCostResult(BaseModel):
    index_name: Optional[str] = None
    table: Optional[str] = None
    estimated_mb: Optional[float] = None
    actual_mb: Optional[float] = None
    notes: list[str] = Field(default_factory=list)


class ConcurrencyCostResult(BaseModel):
    concurrency: int = 1
    measured: bool = False
    before_p95_ms: Optional[float] = None
    after_p95_ms: Optional[float] = None
    latency_change_pct: Optional[float] = None
    before_throughput_qps: Optional[float] = None
    after_throughput_qps: Optional[float] = None
    notes: list[str] = Field(default_factory=list)


class VerificationResult(BaseModel):
    """Result of evaluating one fix candidate against a real database."""

    id: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    project: str = "planguard"
    impact_id: Optional[str] = None
    fix_candidate_id: Optional[str] = None
    fix_title: str = ""
    fix_sql: str = ""
    migration_file: Optional[str] = None
    environment: Optional[str] = None
    isolated: bool = True
    isolation_mode: str = "scratch"
    git_commit: Optional[str] = None
    git_branch: Optional[str] = None
    config_hash: Optional[str] = None
    schema_version_before: str = ""
    schema_version_after: str = ""
    baseline_label: Optional[str] = None
    queries: list[VerificationQueryResult] = Field(default_factory=list)
    verdict: str = "inconclusive"  # resolved | partially_resolved | not_resolved | worse | inconclusive
    resolved: bool = False
    summary: str = ""
    read_improved: bool = False
    residual_regressions: list[str] = Field(default_factory=list)
    introduced_regressions: list[str] = Field(default_factory=list)
    write_cost: WriteCostResult = Field(default_factory=WriteCostResult)
    storage_costs: list[StorageCostResult] = Field(default_factory=list)
    concurrency_cost: ConcurrencyCostResult = Field(default_factory=ConcurrencyCostResult)
    tradeoffs: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def query_results(self) -> dict[str, VerificationQueryResult]:
        return {q.query_id: q for q in self.queries}
