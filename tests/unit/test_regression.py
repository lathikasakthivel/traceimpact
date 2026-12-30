"""Tests for regression scoring and run comparison."""

from __future__ import annotations

import random

import pytest

from traceimpact.analysis.regression import compare_query, compare_run
from traceimpact.analysis.statistics import latency_stats
from traceimpact.config import RegressionConfig, ThresholdsConfig
from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.storage.ids import baseline_from_metrics


def make_metrics(
    query_id: str,
    latencies: list[float],
    *,
    plan=None,
    buffers: BufferStats | None = None,
    fingerprint: str = "fp1",
    name: str | None = None,
    error: str | None = None,
) -> QueryMetrics:
    return QueryMetrics(
        query_id=query_id,
        query_fingerprint=fingerprint,
        query_name=name or query_id,
        sql="SELECT 1",
        stats=latency_stats(latencies),
        latencies_ms=list(latencies),
        plan=plan,
        buffers=buffers,
        execution_time_ms=plan.execution_time_ms if plan is not None else None,
        error=error,
    )


FAST = [10.0, 10.1, 9.9, 10.2, 9.8, 10.05, 10.0, 9.95]
SLOW = [20.0, 20.2, 19.8, 20.1, 19.9, 20.05, 20.0, 19.95]


@pytest.fixture
def baseline_inputs(plan_factory):
    before = make_metrics(
        "q1",
        FAST,
        plan=plan_factory("plan_index_scan.json"),
        buffers=BufferStats(shared_hit=100, shared_read=0),
    )
    after = make_metrics(
        "q1",
        SLOW,
        plan=plan_factory("plan_regressed.json"),
        buffers=BufferStats(shared_hit=17, shared_read=604),
    )
    return before, after


def test_full_regression_detected_with_high_confidence(baseline_inputs):
    before, after = baseline_inputs
    finding = compare_query(before, after)

    assert finding.classification == "regression"
    assert finding.severity == "critical"
    assert finding.score > 70
    assert finding.confidence == "high"
    assert finding.p_value is not None and finding.p_value < 0.05
    assert finding.effect_size is not None and finding.effect_size > 3
    assert finding.latency_change_pct == pytest.approx(98.38, abs=0.1)
    assert finding.latency_before_ms == pytest.approx(before.stats.p95_ms)
    assert finding.latency_after_ms == pytest.approx(after.stats.p95_ms)
    assert finding.plan_changed is True
    assert finding.plan_diff is not None
    assert finding.plan_diff.scan_strategy_changes
    assert finding.buffer_read_before == 0
    assert finding.buffer_read_after == 604
    assert finding.buffer_read_change_pct is None  # 0 -> 604 is not a finite percentage

    reasons = " | ".join(finding.reasons)
    assert "p95 latency increased" in reasons
    assert "Index Scan to Seq Scan" in reasons
    assert "shared buffer reads increased from 0 to 604" in reasons
    assert "row-estimate error increased" in reasons
    assert "statistical test" in reasons and "significant" in reasons

    assert finding.diagnosis is not None
    assert finding.diagnosis.root_cause == "scan_strategy_change"
    assert finding.diagnosis.suggestions


def test_identical_metrics_are_unchanged(baseline_inputs):
    before, _ = baseline_inputs
    finding = compare_query(before, before)

    assert finding.classification == "unchanged"
    assert finding.severity == "none"
    assert finding.score == 0.0
    assert finding.confidence == "low"
    assert finding.plan_changed is False
    assert finding.p_value == pytest.approx(1.0)
    assert finding.latency_change_pct == pytest.approx(0.0)


def test_improvement_classified_when_plan_and_latency_improve(baseline_inputs, plan_factory):
    # Compare the slow baseline against a fast current run with the index plan.
    _, slow_baseline = baseline_inputs
    current = make_metrics(
        "q1",
        FAST,
        plan=plan_factory("plan_index_scan.json"),
        buffers=BufferStats(shared_hit=100, shared_read=0),
    )
    finding = compare_query(slow_baseline, current)

    assert finding.classification == "improvement"
    assert finding.severity == "info"
    assert finding.latency_change_pct < -40
    assert finding.confidence == "high"
    assert finding.diagnosis is not None
    assert finding.diagnosis.root_cause == "scan_strategy_improvement"
    assert finding.score < 35


def test_error_metric_is_critical_regression(baseline_inputs):
    before, _ = baseline_inputs
    finding = compare_query(before, make_metrics("q1", FAST, error="syntax error at or near"))
    assert finding.classification == "error"
    assert finding.severity == "critical"
    assert finding.score == 100.0
    assert finding.error == "syntax error at or near"
    assert "Query failed" in finding.reasons[0]


def test_no_samples_is_error(baseline_inputs):
    before, _ = baseline_inputs
    finding = compare_query(before, make_metrics("q1", []))
    assert finding.classification == "error"
    assert finding.severity == "critical"
    assert finding.score == 100.0
    assert "No benchmark samples" in finding.error


def test_noisy_shift_without_significance_is_noise(plan_factory):
    rng = random.Random(1)
    before = make_metrics("q", [10.0 + rng.uniform(-3, 3) for _ in range(15)], plan=plan_factory("plan_index_scan.json"))
    after = make_metrics("q", [10.6 + rng.uniform(-3, 3) for _ in range(15)], plan=plan_factory("plan_index_scan.json"))
    finding = compare_query(before, after)
    assert finding.classification == "noise"
    assert finding.severity == "none"
    assert finding.p_value is not None and finding.p_value >= 0.05
    assert "not significant" in " ".join(finding.reasons)


def test_sub_millisecond_timing_jitter_is_not_a_regression(plan_factory):
    # A +35% p95 change on a ~1 ms query is only ~0.35 ms and lies below the
    # absolute noise floor, so it must not be reported as a regression.
    before = make_metrics(
        "q",
        [1.00, 1.01, 0.99, 1.02, 0.98, 1.00, 1.01, 0.99],
        plan=plan_factory("plan_index_scan.json"),
    )
    after = make_metrics(
        "q",
        [1.35, 1.36, 1.34, 1.37, 1.33, 1.35, 1.36, 1.34],
        plan=plan_factory("plan_index_scan.json"),
    )
    finding = compare_query(before, after)
    assert finding.latency_change_pct > 20.0
    assert finding.classification != "regression"
    assert finding.severity == "none"
    assert finding.timing_regression is False
    assert "below the absolute noise floor" in " ".join(finding.reasons)

    # Disabling the floor restores the purely relative threshold behaviour.
    relative_only = compare_query(before, after, thresholds=ThresholdsConfig(min_latency_delta_ms=0.0))
    assert relative_only.classification == "regression"
    assert relative_only.severity == "warning"


def test_timing_regression_above_noise_floor_is_still_detected(plan_factory):
    before = make_metrics(
        "q",
        [5.0, 5.01, 4.99, 5.02, 4.98, 5.0, 5.01, 4.99],
        plan=plan_factory("plan_index_scan.json"),
    )
    after = make_metrics(
        "q",
        [6.5, 6.51, 6.49, 6.52, 6.48, 6.5, 6.51, 6.49],
        plan=plan_factory("plan_index_scan.json"),
    )
    finding = compare_query(before, after)
    assert finding.latency_change_pct == pytest.approx(30.0, abs=0.5)
    assert finding.classification == "regression"
    assert finding.severity == "warning"
    assert finding.timing_regression is True
    assert "below the absolute noise floor" not in " ".join(finding.reasons)


def test_few_samples_skip_statistics_but_still_score(plan_factory):
    before = make_metrics("q", [10.0, 10.2, 9.8], plan=plan_factory("plan_index_scan.json"))
    after = make_metrics("q", [30.0, 30.2, 29.8], plan=plan_factory("plan_regressed.json"))
    finding = compare_query(before, after)
    assert finding.p_value is None
    assert finding.effect_size is None
    assert finding.classification == "regression"
    assert finding.confidence == "medium"  # 3+ samples, large latency delta


def test_threshold_overrides_affect_severity(plan_factory):
    before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"))
    after = make_metrics(
        "q",
        [12.5, 12.6, 12.4, 12.7, 12.3, 12.55, 12.5, 12.45],
        plan=plan_factory("plan_index_scan.json"),
    )
    default = compare_query(before, after)
    # ~+24.5% latency with no plan change: above the default 20% threshold.
    assert default.latency_change_pct == pytest.approx(24.5, abs=0.3)
    assert default.classification == "regression"
    assert default.severity == "warning"

    relaxed = compare_query(
        before, after, thresholds=ThresholdsConfig(latency_pct=100.0, p_value=0.0001)
    )
    assert relaxed.classification in {"unchanged", "noise"}
    assert relaxed.severity == "none"


def test_scan_change_threshold_none_suppresses_scan_severity(plan_factory):
    # Identical buffer stats isolate the plan-change signal from buffer reads.
    buffers = BufferStats(shared_hit=100, shared_read=0)
    before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"), buffers=buffers)
    after = make_metrics("q", FAST, plan=plan_factory("plan_regressed.json"), buffers=buffers)
    # Zero the plan weight so only the scan_change threshold controls severity.
    no_plan_weight = RegressionConfig(
        weights={"latency": 0.45, "buffers": 0.25, "plan": 0.0, "estimates": 0.10}
    )
    finding = compare_query(
        before,
        after,
        thresholds=ThresholdsConfig(scan_change="none", latency_pct=1000.0),
        regression_config=no_plan_weight,
    )
    # Plan shape changed but scan_change is disabled, latency is flat and the
    # plan-change contribution to the score is zeroed out.
    assert finding.plan_changed is True
    assert finding.classification == "unchanged"
    assert finding.severity == "none"


def test_scan_change_threshold_info_downgrades_severity(plan_factory):
    buffers = BufferStats(shared_hit=100, shared_read=0)
    before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"), buffers=buffers)
    after = make_metrics("q", FAST, plan=plan_factory("plan_regressed.json"), buffers=buffers)
    no_plan_weight = RegressionConfig(
        weights={"latency": 0.45, "buffers": 0.25, "plan": 0.0, "estimates": 0.10}
    )
    finding = compare_query(
        before,
        after,
        thresholds=ThresholdsConfig(scan_change="info", latency_pct=1000.0),
        regression_config=no_plan_weight,
    )
    assert finding.severity == "info"
    # An informational scan change is reported but not classified as a regression.
    assert finding.classification == "unchanged"


def test_custom_regression_weights_and_scale(plan_factory):
    before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"))
    after = make_metrics("q", SLOW, plan=plan_factory("plan_index_scan.json"))
    light = compare_query(before, after, regression_config=RegressionConfig(weights={"latency": 0.1, "buffers": 0.0, "plan": 0.0, "estimates": 0.0}))
    full = compare_query(before, after)
    assert light.score < full.score
    assert 0.0 <= light.score <= 100.0


class TestCompareRun:
    def test_counts_verdict_and_matching(self, plan_factory):
        before = make_metrics("q1", FAST, plan=plan_factory("plan_index_scan.json"), fingerprint="fp1")
        after = make_metrics("q1", SLOW, plan=plan_factory("plan_regressed.json"), fingerprint="fp1")
        baseline_run = BenchmarkRun(id="r0", environment="test")
        baselines = {
            "q1": baseline_from_metrics(before, baseline_run),
            "q_gone": baseline_from_metrics(make_metrics("q_gone", FAST, fingerprint="fpg"), baseline_run),
        }
        run = BenchmarkRun(
            id="r1",
            environment="test",
            queries=[after, make_metrics("q_new", FAST, fingerprint="fpx")],
        )

        report = compare_run(baselines, run, baseline_label="main")

        assert report.verdict == "fail"
        assert report.baseline_label == "main"
        assert report.environment == "test"
        assert report.counts["total"] == 3
        assert report.counts["regressions"] == 1
        assert report.counts["critical"] == 1
        assert report.counts["new"] == 1
        assert report.counts["missing"] == 1
        assert report.counts["improvements"] == 0
        assert report.counts["unchanged"] == 0
        assert len(report.regressions()) == 1
        assert "1 regression(s) detected" in report.summary
        assert "Verdict: FAIL" in report.summary
        assert {f.query_id: f.classification for f in report.findings} == {
            "q1": "regression",
            "q_new": "new",
            "q_gone": "missing",
        }

    def test_warn_verdict_for_warning_only(self, plan_factory):
        before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"))
        after = make_metrics("q", [13.0, 13.1, 12.9, 13.2, 12.8, 13.05, 13.0, 12.95], plan=plan_factory("plan_index_scan.json"))
        baselines = {"q": baseline_from_metrics(before, BenchmarkRun(id="r0"))}
        report = compare_run(baselines, BenchmarkRun(id="r1", queries=[after]))
        assert report.verdict == "warn"
        assert report.counts["warning"] == 1
        assert report.counts["regressions"] == 1
        assert "Verdict: WARN" in report.summary

    def test_pass_verdict_when_no_changes(self, plan_factory):
        before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"))
        baselines = {"q": baseline_from_metrics(before, BenchmarkRun(id="r0"))}
        report = compare_run(baselines, BenchmarkRun(id="r1", queries=[before]))
        assert report.verdict == "pass"
        assert report.counts["unchanged"] == 1
        assert report.counts["regressions"] == 0

    def test_fingerprint_fallback_matching_when_query_id_changes(self, plan_factory):
        before = make_metrics("old_name", FAST, plan=plan_factory("plan_index_scan.json"), fingerprint="same-fp")
        baselines = {"old_name": baseline_from_metrics(before, BenchmarkRun(id="r0"))}
        current = make_metrics("new_name", SLOW, plan=plan_factory("plan_regressed.json"), fingerprint="same-fp")
        report = compare_run(baselines, BenchmarkRun(id="r1", queries=[current]))
        assert report.counts["regressions"] == 1
        assert report.counts["new"] == 0
        assert report.counts["missing"] == 0
        assert report.findings[0].query_id == "new_name"

    def test_match_by_fingerprint_can_be_disabled(self, plan_factory):
        before = make_metrics("old_name", FAST, plan=plan_factory("plan_index_scan.json"), fingerprint="same-fp")
        baselines = {"old_name": baseline_from_metrics(before, BenchmarkRun(id="r0"))}
        current = make_metrics("new_name", SLOW, plan=plan_factory("plan_regressed.json"), fingerprint="same-fp")
        report = compare_run(baselines, BenchmarkRun(id="r1", queries=[current]), match_by_fingerprint=False)
        assert report.counts["new"] == 1
        assert report.counts["regressions"] == 0
        # The baseline's fingerprint still appears in the run, so it is not
        # additionally reported as missing.
        assert report.counts["missing"] == 0
        assert [f.classification for f in report.findings] == ["new"]

    def test_baseline_object_is_accepted_directly(self, plan_factory):
        before = make_metrics("q", FAST, plan=plan_factory("plan_index_scan.json"))
        baseline = Baseline(
            id="b1",
            query_fingerprint="fp1",
            query_id="q",
            query_name="q",
            sql="SELECT 1",
            stats=before.stats,
            latencies_ms=list(FAST),
            plan=before.plan,
        )
        after = make_metrics("q", SLOW, plan=plan_factory("plan_regressed.json"))
        finding = compare_query(baseline, after)
        assert finding.classification == "regression"
        assert finding.query_fingerprint == "fp1"
