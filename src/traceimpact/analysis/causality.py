"""Performance causality: explain *why* a regression happened.

Layered attribution, from most to least specific:

1. Plan-level attribution — scan/join strategy changes, row-estimate shifts.
2. Operator-level attribution — which plan node contributed most to the delta
   (inspired by OpDiag's operator attribution).
3. Statistical attribution — significance and effect size (computed by the
   regression scorer).
4. Code-level attribution — which changed file/commit touched the query
   (populated by the code-to-query mapper).
"""

from __future__ import annotations

from typing import Optional

from traceimpact.analysis.plan_diff import (
    diff_plans,
    is_improving_scan_change,
    is_worsening_scan_change,
)
from traceimpact.analysis.statistics import pct_change
from traceimpact.models.plan import PlanDiff, PlanIR, PlanNode
from traceimpact.models.regression import Diagnosis, OperatorAttribution


def diagnose_regression(
    before_plan: Optional[PlanIR],
    after_plan: Optional[PlanIR],
    *,
    latency_change_pct: Optional[float] = None,
    buffer_read_before: Optional[int] = None,
    buffer_read_after: Optional[int] = None,
    plan_diff: Optional[PlanDiff] = None,
    changed_files: Optional[list[str]] = None,
    code_match: Optional[str] = None,
    p_value: Optional[float] = None,
) -> Diagnosis:
    """Produce a root-cause diagnosis for an observed performance change."""
    diagnosis = Diagnosis()

    if plan_diff is None and before_plan is not None and after_plan is not None:
        plan_diff = diff_plans(before_plan, after_plan)

    evidence: list[str] = []
    factors: dict = {}

    # ---- code-level attribution (highest specificity) ----------------------
    if code_match:
        diagnosis.root_cause = "code_change"
        diagnosis.confidence = "medium"
        evidence.append(f"Query was traced to code change in {code_match}.")
        factors["code_match"] = code_match

    if changed_files:
        factors["changed_files"] = list(changed_files)

    # ---- plan-level attribution -------------------------------------------
    if plan_diff is not None:
        worsening_scans = [c for c in plan_diff.scan_strategy_changes if is_worsening_scan_change(c)]
        improving_scans = [c for c in plan_diff.scan_strategy_changes if is_improving_scan_change(c)]

        if worsening_scans:
            diagnosis.root_cause = "scan_strategy_change"
            diagnosis.confidence = "high"
            for change in worsening_scans:
                evidence.append(
                    f"Scan on '{change.relation}' changed from {change.old_node_type} to "
                    f"{change.new_node_type}."
                )
                if change.old_value and not change.new_value:
                    evidence.append(f"Index '{change.old_value}' is no longer used for this query.")
            factors["scan_strategy_changes"] = [c.detail for c in worsening_scans]
            diagnosis.suggestions.append(
                "Verify the index still exists and is usable (not dropped, invalid, or type-mismatched)."
            )
            diagnosis.suggestions.append("Run ANALYZE on the affected table to refresh planner statistics.")
        elif improving_scans:
            diagnosis.root_cause = "scan_strategy_improvement"
            diagnosis.confidence = "high"
            for change in improving_scans:
                evidence.append(
                    f"Scan on '{change.relation}' improved from {change.old_node_type} to "
                    f"{change.new_node_type}."
                )
            factors["scan_strategy_changes"] = [c.detail for c in improving_scans]

        if plan_diff.join_strategy_changes and diagnosis.root_cause in {"unknown", "plan_change"}:
            diagnosis.root_cause = "join_strategy_change"
            diagnosis.confidence = "medium"
            for change in plan_diff.join_strategy_changes:
                evidence.append(
                    f"Join strategy changed from {change.old_node_type} to {change.new_node_type}."
                )
            factors["join_strategy_changes"] = [c.detail for c in plan_diff.join_strategy_changes]

        if plan_diff.structure_changed and not evidence:
            diagnosis.root_cause = "plan_change"
            diagnosis.confidence = "medium"
            evidence.append("Execution plan structure changed.")

    # ---- operator-level attribution ---------------------------------------
    if before_plan is not None and after_plan is not None:
        ops = attribute_operators(before_plan, after_plan)
        diagnosis.affected_operators = ops
        if ops:
            top = ops[0]
            if top.change_pct is not None and top.change_pct > 0:
                evidence.append(
                    f"Largest contributor: {top.node_type}"
                    + (f" on '{top.relation}'" if top.relation else "")
                    + f" — {top.metric} changed from {top.before} to {top.after} "
                    + f"({top.change_pct:+.1f}%)."
                )

    # ---- buffer / row-estimate / latency-only attribution ------------------
    if buffer_read_before is not None and buffer_read_after is not None:
        buf_change = pct_change(buffer_read_before, buffer_read_after)
        if buffer_read_after > buffer_read_before and (
            buf_change == float("inf") or buf_change >= 50.0
        ) and buffer_read_after >= 10:
            evidence.append(
                f"Shared buffer reads increased from {buffer_read_before:,} to {buffer_read_after:,} "
                f"({buf_change:+.1f}%)." if buf_change != float("inf") else
                f"Shared buffer reads increased from {buffer_read_before:,} to {buffer_read_after:,}."
            )
            if diagnosis.root_cause == "unknown":
                diagnosis.root_cause = "buffer_increase"
                diagnosis.confidence = "medium"

    if plan_diff is not None:
        before_err = plan_diff.row_estimate_error_before
        after_err = plan_diff.row_estimate_error_after
        if before_err is not None and after_err is not None and after_err > max(10.0, before_err * 2):
            evidence.append(
                f"Planner row-estimate error increased from {before_err:.1f}x to {after_err:.1f}x."
            )
            if diagnosis.root_cause == "unknown":
                diagnosis.root_cause = "row_estimate_error"
                diagnosis.confidence = "medium"
            diagnosis.suggestions.append(
                "Run ANALYZE, inspect column correlation, or raise the statistics target on filtered columns."
            )

    # ---- latency-only fallback --------------------------------------------
    if diagnosis.root_cause == "unknown" and latency_change_pct is not None and latency_change_pct > 20:
        diagnosis.root_cause = "latency_only"
        diagnosis.confidence = "low"
        evidence.append(
            f"Latency increased {latency_change_pct:+.1f}% without a detectable plan structure change."
        )
        diagnosis.suggestions.append(
            "Check data growth, cache state, concurrent load, and whether the query returned more rows."
        )

    if p_value is not None:
        factors["p_value"] = p_value

    diagnosis.evidence = evidence
    diagnosis.factors = factors
    diagnosis.summary = _build_summary(diagnosis, latency_change_pct, buffer_read_before, buffer_read_after)
    return diagnosis


def attribute_operators(before: PlanIR, after: PlanIR) -> list[OperatorAttribution]:
    """Attribute a performance delta to plan operators (OpDiag-inspired).

    Matches operators by (node_type, relation) and ranks by absolute buffer-read
    increase (then time increase). ``contribution_pct`` is the share of the total
    positive buffer delta.
    """
    before_nodes: dict[tuple[str, str], PlanNode] = {}
    for node in before.walk():
        key = (node.node_type, node.relation_name or "")
        before_nodes[key] = node

    candidates: list[OperatorAttribution] = []
    total_positive = 0.0
    for node in after.walk():
        key = (node.node_type, node.relation_name or "")
        old = before_nodes.get(key)
        if old is None:
            continue
        old_reads, new_reads = float(old.buffer_reads), float(node.buffer_reads)
        delta = new_reads - old_reads
        if delta <= 0 and (node.actual_total_time or 0) <= (old.actual_total_time or 0):
            continue
        change_pct = pct_change(old_reads, new_reads) if old_reads else (float("inf") if new_reads else 0.0)
        if delta > 0:
            total_positive += delta
        candidates.append(
            OperatorAttribution(
                path=node.path,
                node_type=node.node_type,
                relation=node.relation_name,
                index_name=node.index_name,
                metric="buffers",
                before=old_reads,
                after=new_reads,
                change_pct=None if change_pct == float("inf") else round(change_pct, 2),
                contribution_pct=None,
                detail=(
                    f"buffer reads {int(old_reads)} → {int(new_reads)}"
                    if change_pct != float("inf")
                    else f"buffer reads {int(old_reads)} → {int(new_reads)} (from zero)"
                ),
            )
        )

    if total_positive > 0:
        for candidate in candidates:
            delta = (candidate.after or 0) - (candidate.before or 0)
            if delta > 0:
                candidate.contribution_pct = round(delta / total_positive * 100.0, 2)

    candidates.sort(
        key=lambda c: (
            (c.after or 0) - (c.before or 0),
            c.change_pct if c.change_pct is not None else 0,
        ),
        reverse=True,
    )
    return candidates[:5]


def _build_summary(
    diagnosis: Diagnosis,
    latency_change_pct: Optional[float],
    buffer_read_before: Optional[int],
    buffer_read_after: Optional[int],
) -> str:
    parts: list[str] = []
    if latency_change_pct is not None:
        direction = "regressed" if latency_change_pct > 0 else "improved"
        parts.append(f"Latency {direction} {abs(latency_change_pct):.1f}%.")
    root = diagnosis.root_cause
    if root == "scan_strategy_change":
        parts.append("Root cause: scan strategy changed to a less efficient plan.")
    elif root == "scan_strategy_improvement":
        parts.append("Root cause: scan strategy improved.")
    elif root == "join_strategy_change":
        parts.append("Root cause: join strategy changed.")
    elif root == "buffer_increase":
        parts.append("Root cause: shared buffer reads increased substantially.")
    elif root == "row_estimate_error":
        parts.append("Root cause: planner row estimates became inaccurate.")
    elif root == "code_change":
        parts.append("Root cause: a related code change was detected.")
    elif root == "latency_only":
        parts.append("Root cause: latency changed without a plan structure change.")
    elif root == "plan_change":
        parts.append("Root cause: execution plan structure changed.")
    else:
        parts.append("Root cause could not be determined from available evidence.")
    return " ".join(parts)
