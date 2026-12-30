"""Analysis engines: statistics, diagnostics, plan diffing, regression and causality."""

from traceimpact.analysis.causality import attribute_operators, diagnose_regression
from traceimpact.analysis.diagnostics import analyze_plan, analyze_sql
from traceimpact.analysis.index_advisor import (
    extract_predicates,
    find_redundant_indexes,
    recommend_indexes,
)
from traceimpact.analysis.plan_diff import diff_plans
from traceimpact.analysis.regression import compare_query, compare_run
from traceimpact.analysis.statistics import (
    bootstrap_ci,
    cohens_d,
    latency_stats,
    mann_whitney_u,
    pct_change,
    percentile,
    welch_ttest,
)

__all__ = [
    "analyze_plan",
    "analyze_sql",
    "attribute_operators",
    "bootstrap_ci",
    "cohens_d",
    "compare_query",
    "compare_run",
    "diagnose_regression",
    "diff_plans",
    "extract_predicates",
    "find_redundant_indexes",
    "latency_stats",
    "mann_whitney_u",
    "pct_change",
    "percentile",
    "recommend_indexes",
    "welch_ttest",
]
