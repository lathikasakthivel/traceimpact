"""Tests for pure-Python statistics used by regression detection."""

from __future__ import annotations

import math

import pytest

from traceimpact.analysis.statistics import (
    bootstrap_ci,
    cohens_d,
    latency_stats,
    mann_whitney_u,
    mean,
    median,
    pct_change,
    percentile,
    remove_outliers_iqr,
    stdev,
    student_t_two_sided_p,
    variance,
    welch_ttest,
)


class TestDescriptive:
    def test_empty_inputs(self):
        assert mean([]) == 0.0
        assert variance([]) == 0.0
        assert stdev([]) == 0.0
        assert percentile([], 50) == 0.0
        assert median([]) == 0.0
        assert latency_stats([]).count == 0

    def test_mean_variance_stdev(self):
        values = [2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0]
        assert mean(values) == pytest.approx(5.0)
        assert variance(values) == pytest.approx(32.0 / 7.0)
        assert stdev(values) == pytest.approx(math.sqrt(32.0 / 7.0))
        assert variance([1.0]) == 0.0

    def test_percentile_linear_interpolation(self):
        values = [1, 2, 3, 4, 5]
        assert percentile(values, 0) == 1
        assert percentile(values, 100) == 5
        assert percentile(values, 50) == 3
        assert percentile(values, 25) == 2
        assert percentile(values, 95) == pytest.approx(4.8)
        assert percentile([7], 95) == 7
        # Unsorted input is handled.
        assert percentile([5, 1, 3, 2, 4], 50) == 3

    def test_latency_stats_fields(self):
        stats = latency_stats([10, 20, 30, 40, 50])
        assert stats.count == 5
        assert stats.min_ms == 10
        assert stats.max_ms == 50
        assert stats.mean_ms == 30
        assert stats.median_ms == 30
        assert stats.p50_ms == 30
        assert stats.p95_ms == pytest.approx(48.0)
        assert stats.p99_ms == pytest.approx(49.6)
        assert stats.stdev_ms == pytest.approx(math.sqrt(250.0))

    def test_remove_outliers_iqr(self):
        assert remove_outliers_iqr([1, 2]) == [1, 2]
        assert remove_outliers_iqr([1, 2, 3, 4]) == [1, 2, 3, 4]
        cleaned = remove_outliers_iqr([10, 11, 12, 13, 14, 1000])
        assert cleaned == [10, 11, 12, 13, 14]
        # Zero IQR keeps everything.
        assert remove_outliers_iqr([5, 5, 5, 5, 5, 5]) == [5, 5, 5, 5, 5, 5]

    def test_pct_change(self):
        assert pct_change(100, 150) == pytest.approx(50.0)
        assert pct_change(100, 50) == pytest.approx(-50.0)
        assert pct_change(0, 0) == 0.0
        assert pct_change(0, 10) == float("inf")


class TestHypothesisTests:
    def test_welch_ttest_detects_large_shift(self):
        before = [10.0, 10.1, 9.9, 10.2, 9.8, 10.05]
        after = [20.0, 20.2, 19.8, 20.1, 19.9, 20.05]
        result = welch_ttest(after, before)
        assert result.t_statistic > 0
        assert result.p_value < 0.001
        assert result.degrees_of_freedom > 0

    def test_welch_ttest_identical_samples_is_not_significant(self):
        samples = [10.0, 11.0, 9.0, 10.5, 9.5]
        result = welch_ttest(samples, samples)
        assert result.t_statistic == 0.0
        assert result.p_value == pytest.approx(1.0)

    def test_welch_ttest_insufficient_samples(self):
        result = welch_ttest([1.0], [2.0, 3.0])
        assert result.p_value == 1.0
        assert result.degrees_of_freedom == 0.0

    def test_student_t_known_values(self):
        # Two-sided p for t=2.228, df=10 is ~0.05.
        assert student_t_two_sided_p(2.228, 10) == pytest.approx(0.05, abs=0.002)
        assert student_t_two_sided_p(0.0, 10) == pytest.approx(1.0)
        assert student_t_two_sided_p(1.0, 0) == 1.0
        assert student_t_two_sided_p(float("inf"), 5) == 0.0

    def test_mann_whitney_u_separated_samples(self):
        before = [1.0, 2.0, 3.0, 4.0, 5.0]
        after = [10.0, 11.0, 12.0, 13.0, 14.0]
        result = mann_whitney_u(after, before)
        assert result.u_statistic == 0.0
        assert result.p_value < 0.05

    def test_mann_whitney_u_identical_distributions(self):
        samples = [1.0, 2.0, 3.0, 4.0]
        result = mann_whitney_u(samples, samples)
        assert result.p_value == pytest.approx(1.0)
        assert mann_whitney_u([], samples).p_value == 1.0

    def test_cohens_d(self):
        before = [10.0, 10.1, 9.9, 10.2, 9.8]
        after = [12.0, 12.1, 11.9, 12.2, 11.8]
        d = cohens_d(after, before)
        assert d > 3.0
        assert cohens_d(before, before) == 0.0
        assert cohens_d([1.0], before) == 0.0

    def test_bootstrap_ci_is_deterministic_and_brackets_median(self):
        values = [10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0]
        low, high = bootstrap_ci(values, n_resamples=300, seed=7)
        assert (low, high) == bootstrap_ci(values, n_resamples=300, seed=7)
        assert low <= median(values) <= high
        assert low < high
        assert bootstrap_ci([]) == (0.0, 0.0)
        assert bootstrap_ci([3.5]) == (3.5, 3.5)
