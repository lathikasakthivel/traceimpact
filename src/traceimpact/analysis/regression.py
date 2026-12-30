"""Regression scoring and comparison engine.

Combines four evidence signals into a bounded 0–100 score:

* latency delta (p95, wall-clock),
* buffer-read delta,
* plan-structure change (scan/join strategy),
* row-estimate error change,

and applies statistical significance testing (Welch's t-test and Mann-Whitney
U) with effect size (Cohen's d) to separate real regressions from benchmark
noise.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from traceimpact.analysis.causality import diagnose_regression
from traceimpact.analysis.plan_diff import (
    diff_plans,
    is_improving_scan_change,
    is_worsening_scan_change,
)
from traceimpact.analysis.statistics import (
    bootstrap_change_ci,
    coefficient_of_variation_pct,
    cohens_d,
    mann_whitney_u,
    pct_change,
    welch_ttest,
)
from traceimpact.config import RegressionConfig, ThresholdsConfig
from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BufferStats, LatencyStats, QueryMetrics
from traceimpact.models.plan import PlanIR
from traceimpact.models.regression import ComparisonReport, RegressionFinding

_SEVERITY_ORDER = {"none": 0, "info": 1, "warning": 2, "critical": 3}
# Coefficient of variation above which latency samples are flagged as noisy.
_HIGH_VARIABILITY_CV_PCT = 25.0


def _max_severity(a: str, b: str) -> str:
    return a if _SEVERITY_ORDER.get(a, 0) >= _SEVERITY_ORDER.get(b, 0) else b


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


@dataclass
class _BeforeView:
    query_id: str
    query_fingerprint: str
    query_name: Optional[str]
    stats: LatencyStats
    latencies: list[float]
    buffers: Optional[BufferStats]
    plan: Optional[PlanIR]
    execution_time_ms: Optional[float]
    planning_time_ms: Optional[float]


def _before_view(baseline: Baseline | QueryMetrics) -> _BeforeView:
    if isinstance(baseline, Baseline):
        return _BeforeView(
            query_id=baseline.query_id,
            query_fingerprint=baseline.query_fingerprint,
            query_name=baseline.query_name,
            stats=baseline.stats,
            latencies=list(baseline.latencies_ms),
            buffers=baseline.buffers,
            plan=baseline.plan,
            execution_time_ms=baseline.execution_time_ms,
            planning_time_ms=baseline.planning_time_ms,
        )
    # QueryMetrics
    execution_time = baseline.execution_time_ms
    planning_time = baseline.planning_time_ms
    if execution_time is None and baseline.plan is not None:
        execution_time = baseline.plan.execution_time_ms
    if planning_time is None and baseline.plan is not None:
        planning_time = baseline.plan.planning_time_ms
    buffers = baseline.buffers
    if buffers is None and baseline.plan is not None:
        totals = baseline.plan.buffer_totals()
        buffers = BufferStats(**totals)
    return _BeforeView(
        query_id=baseline.query_id,
        query_fingerprint=baseline.query_fingerprint,
        query_name=baseline.query_name,
        stats=baseline.stats,
        latencies=list(baseline.latencies_ms),
        buffers=buffers,
        plan=baseline.plan,
        execution_time_ms=execution_time,
        planning_time_ms=planning_time,
    )


def compare_query(
    baseline: Baseline | QueryMetrics,
    current: QueryMetrics,
    *,
    thresholds: Optional[ThresholdsConfig] = None,
    regression_config: Optional[RegressionConfig] = None,
) -> RegressionFinding:
    """Compare one query's current metrics against its baseline."""
    t = thresholds or ThresholdsConfig()
    rc = regression_config or RegressionConfig()
    before = _before_view(baseline)

    finding = RegressionFinding(
        query_id=current.query_id,
        query_fingerprint=current.query_fingerprint or before.query_fingerprint,
        query_name=current.query_name or before.query_name,
        sample_size_before=before.stats.count,
        sample_size_after=current.stats.count,
    )

    if current.error is not None:
        finding.classification = "error"
        finding.severity = "critical"
        finding.error = current.error
        finding.reasons = [f"Query failed during benchmarking: {current.error}"]
        finding.score = 100.0
        return finding
    if current.stats.count == 0:
        finding.classification = "error"
        finding.severity = "critical"
        finding.error = "No benchmark samples collected."
        finding.reasons = [finding.error]
        finding.score = 100.0
        return finding

    # ---- latency ----------------------------------------------------------
    before_p95 = before.stats.p95_ms
    after_p95 = current.stats.p95_ms
    finding.latency_before_ms = before_p95
    finding.latency_after_ms = after_p95
    latency_change = pct_change(before_p95, after_p95)
    latency_change_finite = math.isfinite(latency_change)
    finding.latency_change_pct = round(latency_change, 2) if latency_change_finite else None

    # ---- sample quality / uncertainty -------------------------------------
    before_samples = len(before.latencies)
    after_samples = len(current.latencies_ms)
    if before_samples >= 2:
        cv_before = coefficient_of_variation_pct(before.latencies)
        finding.cv_before_pct = round(cv_before, 2)
    else:
        cv_before = None
    if after_samples >= 2:
        cv_after = coefficient_of_variation_pct(current.latencies_ms)
        finding.cv_after_pct = round(cv_after, 2)
    else:
        cv_after = None
    if cv_before is not None and cv_after is not None and max(cv_before, cv_after) >= _HIGH_VARIABILITY_CV_PCT:
        finding.high_variability = True
        finding.notes.append(
            f"high latency variability (CV before={cv_before:.1f}%, after={cv_after:.1f}%); "
            "treat timing changes with caution"
        )
    if min(before.stats.count, current.stats.count) < t.min_iterations_for_stats:
        finding.insufficient_samples = True
        finding.notes.append(
            f"insufficient samples for statistical significance "
            f"(before={before.stats.count}, after={current.stats.count}; need >= {t.min_iterations_for_stats} each)"
        )
    if before_samples >= 2 and after_samples >= 2:
        ci_low, ci_high = bootstrap_change_ci(before.latencies, current.latencies_ms)
        finding.latency_change_ci_low_pct = round(ci_low, 2)
        finding.latency_change_ci_high_pct = round(ci_high, 2)

    # ---- execution time ---------------------------------------------------
    before_exec = before.execution_time_ms
    after_exec = current.execution_time_ms
    if after_exec is None and current.plan is not None:
        after_exec = current.plan.execution_time_ms
    finding.execution_time_before_ms = before_exec
    finding.execution_time_after_ms = after_exec
    if before_exec is not None and after_exec is not None:
        exec_change = pct_change(before_exec, after_exec)
        finding.execution_time_change_pct = round(exec_change, 2) if math.isfinite(exec_change) else None

    # ---- buffers ----------------------------------------------------------
    before_reads = before.buffers.total_reads if before.buffers is not None else None
    after_buffers = current.buffers
    if after_buffers is None and current.plan is not None:
        totals = current.plan.buffer_totals()
        after_buffers = BufferStats(**totals)
    after_reads = after_buffers.total_reads if after_buffers is not None else None
    finding.buffer_read_before = before_reads
    finding.buffer_read_after = after_reads
    buffer_change: Optional[float] = None
    if before_reads is not None and after_reads is not None and (before_reads or after_reads):
        buffer_change = pct_change(before_reads, after_reads)
        finding.buffer_read_change_pct = round(buffer_change, 2) if math.isfinite(buffer_change) else None

    # ---- plan diff --------------------------------------------------------
    plan_diff = None
    if before.plan is not None and current.plan is not None:
        plan_diff = diff_plans(before.plan, current.plan)
        finding.plan_diff = plan_diff
        finding.plan_changed = plan_diff.changed

    worsening_scans = []
    improving_scans = []
    if plan_diff is not None:
        worsening_scans = [c for c in plan_diff.scan_strategy_changes if is_worsening_scan_change(c)]
        improving_scans = [c for c in plan_diff.scan_strategy_changes if is_improving_scan_change(c)]

    # ---- statistical significance -----------------------------------------
    p_value: Optional[float] = None
    effect: Optional[float] = None
    significant = False
    if (
        len(before.latencies) >= t.min_iterations_for_stats
        and len(current.latencies_ms) >= t.min_iterations_for_stats
    ):
        welch = welch_ttest(current.latencies_ms, before.latencies)
        mw = mann_whitney_u(current.latencies_ms, before.latencies)
        p_value = min(welch.p_value, mw.p_value)
        effect = cohens_d(current.latencies_ms, before.latencies)
        significant = p_value < t.p_value and abs(effect) >= t.min_effect
    finding.p_value = round(p_value, 6) if p_value is not None else None
    finding.effect_size = round(effect, 3) if effect is not None else None
    finding.statistically_significant = bool(significant)
    if p_value is None:
        finding.statistical_status = "insufficient_samples" if finding.insufficient_samples else "not_assessed"
    else:
        finding.statistical_status = "significant" if significant else "not_significant"

    # ---- score components -------------------------------------------------
    latency_pct = latency_change if latency_change_finite else (100.0 if after_p95 > before_p95 else 0.0)
    latency_delta_ms = after_p95 - before_p95
    floor_ms = max(float(t.min_latency_delta_ms), 0.0)
    latency_regression = latency_pct >= t.latency_pct and latency_delta_ms >= floor_ms
    latency_improvement = latency_pct <= -t.latency_pct and latency_delta_ms <= -floor_ms
    if (
        abs(latency_pct) >= t.latency_pct
        and abs(latency_delta_ms) < floor_ms
        and not (worsening_scans or improving_scans)
    ):
        finding.notes.append(
            f"p95 change {latency_delta_ms:+.2f} ms is below the absolute noise floor "
            f"(thresholds.min_latency_delta_ms={floor_ms:g} ms); not treated as a timing signal"
        )
    latency_component = 0.0
    if latency_pct > 0 and latency_delta_ms >= floor_ms:
        latency_component = _clamp(latency_pct / (t.latency_pct * 2.0))

    buffer_component = 0.0
    if before_reads is not None and after_reads is not None and after_reads > before_reads:
        delta_reads = after_reads - before_reads
        if delta_reads >= 10:
            if before_reads == 0:
                buffer_component = 1.0
            else:
                buffer_component = _clamp(
                    ((after_reads - before_reads) / before_reads * 100.0) / (t.buffer_read_pct * 2.0)
                )

    plan_component = 0.0
    if worsening_scans:
        plan_component = 1.0
    elif plan_diff is not None and plan_diff.join_strategy_changes:
        plan_component = 0.6
    elif plan_diff is not None and plan_diff.structure_changed:
        plan_component = 0.4
    elif plan_diff is not None and plan_diff.scan_strategy_changes and not improving_scans:
        plan_component = 0.2

    estimate_component = 0.0
    if plan_diff is not None:
        before_err = plan_diff.row_estimate_error_before
        after_err = plan_diff.row_estimate_error_after
        if (
            before_err is not None
            and after_err is not None
            and after_err > t.row_estimate_error
            and after_err > before_err * 2
        ):
            estimate_component = _clamp(math.log10(after_err) / 3.0)

    weights = rc.weights
    raw_score = (
        weights.latency * latency_component
        + weights.buffers * buffer_component
        + weights.plan * plan_component
        + weights.estimates * estimate_component
    )
    score = _clamp(raw_score * rc.score_scale) * 100.0
    finding.score = round(score, 2)

    # ---- severity ---------------------------------------------------------
    severity = "none"
    if latency_pct > 0 and latency_delta_ms >= floor_ms:
        if latency_pct >= t.latency_pct * 2.0:
            severity = _max_severity(severity, "critical")
        elif latency_pct >= t.latency_pct:
            severity = _max_severity(severity, "warning")
    if worsening_scans and t.scan_change != "none":
        severity = _max_severity(severity, t.scan_change)
    if plan_diff is not None and plan_diff.join_strategy_changes and t.join_change != "none":
        severity = _max_severity(severity, t.join_change)
    if buffer_component >= 0.5:
        severity = _max_severity(severity, "warning")
    if score >= rc.critical_score:
        severity = _max_severity(severity, "critical")
    elif score >= rc.warning_score:
        severity = _max_severity(severity, "warning")

    # ---- confidence -------------------------------------------------------
    if (
        p_value is not None
        and p_value < t.p_value
        and effect is not None
        and abs(effect) >= t.min_effect
        and len(before.latencies) >= t.min_iterations_for_stats
        and len(current.latencies_ms) >= t.min_iterations_for_stats
    ):
        finding.confidence = "high"
    elif (
        len(before.latencies) >= 3
        and len(current.latencies_ms) >= 3
        and (
            (p_value is not None and p_value < t.p_value)
            or latency_regression
            or latency_improvement
            or bool(worsening_scans)
        )
    ):
        finding.confidence = "medium"
    else:
        finding.confidence = "low"

    if finding.high_variability:
        # Noisy measurements cannot support high confidence even when the
        # point estimate clears the threshold.
        if finding.confidence == "high":
            finding.confidence = "medium"
        elif finding.confidence == "medium":
            finding.confidence = "low"

    # ---- classification ---------------------------------------------------
    worsening_signal = (
        latency_regression
        or bool(worsening_scans)
        or buffer_component >= 0.5
        or estimate_component >= 0.5
    )
    improving_signal = (
        latency_improvement
        or bool(improving_scans)
        or (before_reads is not None and after_reads is not None and before_reads >= 10 and after_reads < before_reads * 0.5)
    )

    if severity in {"warning", "critical"} and worsening_signal:
        finding.classification = "regression"
        finding.severity = severity
    elif improving_signal and not worsening_signal:
        finding.classification = "improvement"
        finding.severity = "info"
    elif (
        abs(latency_pct) >= 5.0
        and p_value is not None
        and p_value >= t.p_value
        and not (plan_diff and plan_diff.changed)
    ):
        finding.classification = "noise"
        finding.severity = "none"
    else:
        finding.classification = "unchanged"
        # Preserve informational threshold severities (e.g. scan_change: info)
        # while never reporting a regression-level severity on a non-regression.
        finding.severity = severity if severity == "info" else "none"

    # ---- plan vs timing separation ----------------------------------------
    finding.plan_regression = bool(worsening_scans) or (
        plan_diff is not None
        and bool(plan_diff.join_strategy_changes)
        and t.join_change != "none"
    )
    finding.timing_regression = (
        latency_regression
        or buffer_component >= 0.5
        or estimate_component >= 0.5
    )
    if finding.classification == "regression":
        if finding.plan_regression and finding.timing_regression:
            finding.regression_kind = "plan_and_timing"
        elif finding.plan_regression:
            finding.regression_kind = "plan"
        elif finding.timing_regression:
            finding.regression_kind = "timing"
        else:
            finding.regression_kind = "none"
    elif finding.classification == "error":
        finding.regression_kind = "error"

    # ---- reasons ----------------------------------------------------------
    reasons: list[str] = []
    if finding.latency_change_pct is not None and abs(latency_change) >= 1.0:
        direction = "increased" if latency_change > 0 else "decreased"
        reasons.append(
            f"p95 latency {direction} {abs(latency_change):.1f}% "
            f"({before_p95:.2f} ms → {after_p95:.2f} ms)"
        )
    if worsening_scans:
        for change in worsening_scans:
            reasons.append(change.detail)
    if improving_scans:
        for change in improving_scans:
            reasons.append(change.detail)
    if buffer_component >= 0.25 and before_reads is not None and after_reads is not None:
        if buffer_change is not None and math.isfinite(buffer_change):
            reasons.append(
                f"shared buffer reads increased {buffer_change:.1f}% ({before_reads:,} → {after_reads:,})"
            )
        else:
            reasons.append(f"shared buffer reads increased from {before_reads:,} to {after_reads:,}")
    if estimate_component > 0 and plan_diff is not None:
        reasons.append(
            f"row-estimate error increased from {plan_diff.row_estimate_error_before:.1f}x "
            f"to {plan_diff.row_estimate_error_after:.1f}x"
        )
    if plan_diff is not None and plan_diff.changed and not (worsening_scans or improving_scans):
        reasons.append(plan_diff.summary)
    if p_value is not None:
        reasons.append(
            f"statistical test p={p_value:.4f}, Cohen's d={effect:.2f} "
            f"({'significant' if significant else 'not significant'})"
        )
    if (
        finding.latency_change_ci_low_pct is not None
        and finding.latency_change_ci_high_pct is not None
        and (finding.classification in {"regression", "improvement"} or abs(latency_pct) >= 5.0)
    ):
        reasons.append(
            f"bootstrap 95% CI for median change: {finding.latency_change_ci_low_pct:+.1f}% "
            f"to {finding.latency_change_ci_high_pct:+.1f}%"
        )
    reasons.extend(finding.notes)
    finding.reasons = reasons

    # ---- diagnosis --------------------------------------------------------
    finding.diagnosis = diagnose_regression(
        before.plan,
        current.plan,
        latency_change_pct=finding.latency_change_pct,
        buffer_read_before=before_reads,
        buffer_read_after=after_reads,
        plan_diff=plan_diff,
        p_value=p_value,
    )
    return finding


def _environment_comparability(baselines: dict[str, Baseline], run) -> tuple[Optional[bool], list[str], list[str]]:
    """Compare captured environment metadata between baseline and current run."""
    differences: list[str] = []
    notes: list[str] = []
    baseline_env: Optional[dict] = None
    baseline_obj = next(iter(baselines.values()), None)
    if baseline_obj is not None and isinstance(baseline_obj.metadata, dict):
        candidate = baseline_obj.metadata.get("environment")
        if isinstance(candidate, dict):
            baseline_env = candidate
    current_env = (run.metadata or {}).get("environment") if isinstance(run.metadata, dict) else None
    if not isinstance(current_env, dict):
        current_env = None
    if baseline_env is None or current_env is None:
        notes.append(
            "Environment metadata is unavailable for the baseline or current run; "
            "timing comparability could not be verified."
        )
        return None, differences, notes

    def _compare(label: str, before, after) -> None:
        if before is None or after is None:
            return
        if str(before) != str(after):
            differences.append(f"{label}: baseline={before} current={after}")

    _compare("platform.system", (baseline_env.get("platform") or {}).get("system"), (current_env.get("platform") or {}).get("system"))
    _compare("platform.release", (baseline_env.get("platform") or {}).get("release"), (current_env.get("platform") or {}).get("release"))
    _compare("platform.machine", (baseline_env.get("platform") or {}).get("machine"), (current_env.get("platform") or {}).get("machine"))
    _compare("python_version", baseline_env.get("python_version"), current_env.get("python_version"))
    _compare("postgres_version", baseline_env.get("postgres_version"), current_env.get("postgres_version"))
    _compare("profile", baseline_env.get("profile"), current_env.get("profile"))
    _compare("cache_mode", baseline_env.get("cache_mode"), current_env.get("cache_mode"))
    if run.dataset_size is not None or baseline_obj.dataset_size is not None:
        _compare("dataset_size", baseline_obj.dataset_size, run.dataset_size)
    _compare("concurrency", baseline_obj.concurrency, run.concurrency)
    baseline_settings = baseline_env.get("settings") or {}
    current_settings = current_env.get("settings") or {}
    if isinstance(baseline_settings, dict) and isinstance(current_settings, dict):
        for key in sorted(set(baseline_settings) | set(current_settings)):
            _compare(f"settings.{key}", baseline_settings.get(key), current_settings.get(key))
    if differences:
        notes.append(
            "Environment differs from the baseline; timing deltas may reflect environment changes "
            "rather than query or schema changes."
        )
        return False, differences, notes
    return True, differences, notes


def compare_run(
    baselines: dict[str, Baseline],
    run,
    *,
    thresholds: Optional[ThresholdsConfig] = None,
    regression_config: Optional[RegressionConfig] = None,
    baseline_label: Optional[str] = None,
    match_by_fingerprint: bool = True,
) -> ComparisonReport:
    """Compare a :class:`BenchmarkRun` against a mapping of baselines.

    ``baselines`` may be keyed by ``query_id`` (preferred, stable across SQL
    edits) or by fingerprint. Matching order: query_id → fingerprint.
    """
    t = thresholds or ThresholdsConfig()
    rc = regression_config or RegressionConfig()
    findings: list[RegressionFinding] = []
    matched_baseline_ids: set[str] = set()
    by_fingerprint = {b.query_fingerprint: b for b in baselines.values()}

    for current in run.queries:
        baseline = baselines.get(current.query_id)
        if baseline is None and match_by_fingerprint:
            baseline = by_fingerprint.get(current.query_fingerprint)
        if baseline is not None:
            matched_baseline_ids.add(baseline.id)
            findings.append(
                compare_query(baseline, current, thresholds=t, regression_config=rc)
            )
        else:
            findings.append(
                RegressionFinding(
                    query_id=current.query_id,
                    query_fingerprint=current.query_fingerprint,
                    query_name=current.query_name,
                    classification="new",
                    severity="info",
                    latency_after_ms=current.stats.p95_ms if current.stats.count else None,
                    reasons=["No baseline found for this query; it will be treated as new."],
                )
            )

    # Baselines that were not re-measured in this run.
    current_ids = {q.query_id for q in run.queries}
    current_fps = {q.query_fingerprint for q in run.queries}
    for baseline in baselines.values():
        if baseline.id in matched_baseline_ids:
            continue
        if baseline.query_id in current_ids or baseline.query_fingerprint in current_fps:
            continue
        findings.append(
            RegressionFinding(
                query_id=baseline.query_id,
                query_fingerprint=baseline.query_fingerprint,
                query_name=baseline.query_name,
                classification="missing",
                severity="info",
                latency_before_ms=baseline.stats.p95_ms,
                reasons=["Baseline query was not present in the current benchmark run."],
            )
        )

    report = ComparisonReport(
        id=uuid.uuid4().hex[:12],
        created_at=datetime.now(timezone.utc).isoformat(),
        baseline_label=baseline_label,
        environment=run.environment,
        git_commit=run.git_commit,
        git_branch=run.git_branch,
        findings=findings,
    )
    comparable, differences, env_notes = _environment_comparability(baselines, run)
    report.environment_comparable = comparable
    report.environment_differences = differences
    report.notes.extend(env_notes)
    insufficient = [f for f in findings if f.insufficient_samples]
    if insufficient:
        report.notes.append(
            f"{len(insufficient)} comparison(s) used fewer samples than thresholds.min_iterations_for_stats; "
            "statistical significance was not assessed for those queries."
        )
    noisy = [f for f in findings if f.high_variability]
    if noisy:
        report.notes.append(
            f"{len(noisy)} comparison(s) showed high latency variability (CV >= {_HIGH_VARIABILITY_CV_PCT:.0f}%)."
        )
    counts: dict[str, int] = {
        "total": len(findings),
        "regressions": 0,
        "improvements": 0,
        "unchanged": 0,
        "noise": 0,
        "new": 0,
        "missing": 0,
        "error": 0,
        "critical": 0,
        "warning": 0,
        "info": 0,
    }
    class_keys = {"regression": "regressions", "improvement": "improvements"}
    for finding in findings:
        key = class_keys.get(finding.classification, finding.classification)
        if key in counts:
            counts[key] += 1
        if finding.severity in counts:
            counts[finding.severity] += 1
    report.counts = counts

    if counts["critical"] > 0:
        report.verdict = "fail"
    elif counts["warning"] > 0:
        report.verdict = "warn"
    else:
        report.verdict = "pass"

    regressions = [f for f in findings if f.classification == "regression"]
    if regressions:
        worst = max(regressions, key=lambda f: f.score)
        report.summary = (
            f"{len(regressions)} regression(s) detected; worst: {worst.query_name or worst.query_id} "
            f"(score {worst.score:.0f}, {worst.severity}). Verdict: {report.verdict.upper()}."
        )
    else:
        report.summary = (
            f"No regressions detected across {counts['total']} query comparison(s). "
            f"Verdict: {report.verdict.upper()}."
        )
    return report
