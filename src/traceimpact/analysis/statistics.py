"""Statistical primitives for regression detection.

Implemented in pure Python so TraceImpact has no heavy numerical dependency.
Includes percentiles, Welch's t-test, Mann-Whitney U, Cohen's d, bootstrap
confidence intervals and IQR outlier removal.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Callable, Sequence

from traceimpact.models.benchmark import LatencyStats


# ---------------------------------------------------------------------------
# Descriptive statistics
# ---------------------------------------------------------------------------


def mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def variance(values: Sequence[float]) -> float:
    """Sample variance (n-1)."""
    n = len(values)
    if n < 2:
        return 0.0
    m = mean(values)
    return sum((v - m) ** 2 for v in values) / (n - 1)


def stdev(values: Sequence[float]) -> float:
    return math.sqrt(variance(values))


def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolation percentile, ``p`` in [0, 100]."""
    if not values:
        return 0.0
    if p <= 0:
        return min(values)
    if p >= 100:
        return max(values)
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (p / 100.0) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    weight = rank - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def median(values: Sequence[float]) -> float:
    return percentile(values, 50.0)


def latency_stats(values: Sequence[float]) -> LatencyStats:
    if not values:
        return LatencyStats()
    return LatencyStats(
        count=len(values),
        min_ms=float(min(values)),
        mean_ms=float(mean(values)),
        median_ms=float(median(values)),
        p50_ms=float(percentile(values, 50.0)),
        p95_ms=float(percentile(values, 95.0)),
        p99_ms=float(percentile(values, 99.0)),
        max_ms=float(max(values)),
        stdev_ms=float(stdev(values)),
    )


def remove_outliers_iqr(values: Sequence[float], factor: float = 1.5) -> list[float]:
    """Return values inside the IQR fences (Tukey's rule)."""
    if len(values) < 4:
        return list(values)
    ordered = sorted(values)
    q1 = percentile(ordered, 25.0)
    q3 = percentile(ordered, 75.0)
    iqr = q3 - q1
    if iqr == 0:
        return list(ordered)
    low = q1 - factor * iqr
    high = q3 + factor * iqr
    return [v for v in ordered if low <= v <= high]


# ---------------------------------------------------------------------------
# Incomplete beta / Student t distribution
# ---------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    max_iter = 200
    eps = 3e-12
    fpmin = 1e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """I_x(a, b) — the regularized incomplete beta function."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def student_t_two_sided_p(t: float, df: float) -> float:
    """Two-sided p-value for a Student t statistic with ``df`` degrees of freedom."""
    if df <= 0:
        return 1.0
    if math.isinf(t):
        return 0.0
    x = df / (df + t * t)
    return max(0.0, min(1.0, regularized_incomplete_beta(df / 2.0, 0.5, x)))


# ---------------------------------------------------------------------------
# Hypothesis tests
# ---------------------------------------------------------------------------


@dataclass
class TTestResult:
    t_statistic: float
    degrees_of_freedom: float
    p_value: float


def welch_ttest(a: Sequence[float], b: Sequence[float]) -> TTestResult:
    """Welch's unequal-variance two-sample t-test (two-sided)."""
    n_a, n_b = len(a), len(b)
    if n_a < 2 or n_b < 2:
        return TTestResult(0.0, 0.0, 1.0)
    mean_a, mean_b = mean(a), mean(b)
    var_a, var_b = variance(a), variance(b)
    se_sq = var_a / n_a + var_b / n_b
    if se_sq <= 0.0:
        return TTestResult(0.0, float(n_a + n_b - 2), 1.0)
    t = (mean_a - mean_b) / math.sqrt(se_sq)
    numerator = se_sq**2
    denominator = (var_a / n_a) ** 2 / (n_a - 1) + (var_b / n_b) ** 2 / (n_b - 1)
    df = numerator / denominator if denominator > 0 else float(n_a + n_b - 2)
    p = student_t_two_sided_p(t, df)
    return TTestResult(t_statistic=t, degrees_of_freedom=df, p_value=p)


@dataclass
class MannWhitneyResult:
    u_statistic: float
    p_value: float


def _average_ranks(values: Sequence[float]) -> tuple[list[float], float]:
    """Return average ranks and the tie-correction term sum(t^3 - t)."""
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * len(values)
    tie_term = 0.0
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        t = j - i + 1
        if t > 1:
            tie_term += t**3 - t
        i = j + 1
    return ranks, tie_term


def mann_whitney_u(a: Sequence[float], b: Sequence[float]) -> MannWhitneyResult:
    """Two-sided Mann-Whitney U test using the normal approximation with tie correction."""
    n1, n2 = len(a), len(b)
    if n1 == 0 or n2 == 0:
        return MannWhitneyResult(0.0, 1.0)
    combined = list(a) + list(b)
    ranks, tie_term = _average_ranks(combined)
    r1 = sum(ranks[:n1])
    u1 = r1 - n1 * (n1 + 1) / 2.0
    u2 = n1 * n2 - u1
    u = min(u1, u2)
    mean_u = n1 * n2 / 2.0
    n = n1 + n2
    if n <= 1:
        return MannWhitneyResult(u, 1.0)
    variance_u = (n1 * n2 / 12.0) * ((n + 1) - tie_term / (n * (n - 1)))
    if variance_u <= 0:
        return MannWhitneyResult(u, 1.0)
    sigma = math.sqrt(variance_u)
    # Continuity correction for the two-sided test.
    z = (abs(u - mean_u) - 0.5) / sigma
    z = max(z, 0.0)
    p = math.erfc(z / math.sqrt(2.0))
    return MannWhitneyResult(u_statistic=u, p_value=max(0.0, min(1.0, p)))


def cohens_d(a: Sequence[float], b: Sequence[float]) -> float:
    """Cohen's d effect size (pooled standard deviation)."""
    n_a, n_b = len(a), len(b)
    if n_a < 2 or n_b < 2:
        return 0.0
    var_a, var_b = variance(a), variance(b)
    pooled_var = ((n_a - 1) * var_a + (n_b - 1) * var_b) / (n_a + n_b - 2)
    if pooled_var <= 0:
        return 0.0
    return (mean(a) - mean(b)) / math.sqrt(pooled_var)


def bootstrap_ci(
    values: Sequence[float],
    statistic: Callable[[Sequence[float]], float] = median,
    *,
    n_resamples: int = 1000,
    alpha: float = 0.05,
    seed: int = 42,
) -> tuple[float, float]:
    """Percentile bootstrap confidence interval."""
    if not values:
        return (0.0, 0.0)
    if len(values) == 1:
        return (values[0], values[0])
    rng = random.Random(seed)
    n = len(values)
    estimates = []
    for _ in range(n_resamples):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        estimates.append(statistic(sample))
    lower = percentile(estimates, 100.0 * alpha / 2.0)
    upper = percentile(estimates, 100.0 * (1.0 - alpha / 2.0))
    return (lower, upper)


def coefficient_of_variation_pct(values: Sequence[float]) -> float:
    """Coefficient of variation (stdev / mean * 100), 0 when mean is zero."""
    if len(values) < 2:
        return 0.0
    m = mean(values)
    if m == 0:
        return 0.0
    return stdev(values) / abs(m) * 100.0


def bootstrap_change_ci(
    before: Sequence[float],
    after: Sequence[float],
    *,
    statistic: Callable[[Sequence[float]], float] = median,
    n_resamples: int = 500,
    alpha: float = 0.05,
    seed: int = 42,
) -> tuple[float, float]:
    """Percentile bootstrap CI for the percentage change (after vs before).

    Resamples both groups independently and computes
    ``pct_change(statistic(before), statistic(after))``. Non-finite estimates
    (for example a zero baseline statistic) are skipped; when no finite
    resample exists, ``(0.0, 0.0)`` is returned.
    """
    if not before or not after:
        return (0.0, 0.0)
    rng = random.Random(seed)
    n_before, n_after = len(before), len(after)
    estimates: list[float] = []
    for _ in range(max(1, n_resamples)):
        sample_before = [before[rng.randrange(n_before)] for _ in range(n_before)]
        sample_after = [after[rng.randrange(n_after)] for _ in range(n_after)]
        before_stat = statistic(sample_before)
        after_stat = statistic(sample_after)
        change = pct_change(before_stat, after_stat)
        if math.isfinite(change):
            estimates.append(change)
    if not estimates:
        return (0.0, 0.0)
    lower = percentile(estimates, 100.0 * alpha / 2.0)
    upper = percentile(estimates, 100.0 * (1.0 - alpha / 2.0))
    return (lower, upper)


def pct_change(before: float, after: float) -> float:
    """Percentage change from ``before`` to ``after`` (0 if before is zero)."""
    if before == 0:
        return 0.0 if after == 0 else float("inf")
    return (after - before) / abs(before) * 100.0
