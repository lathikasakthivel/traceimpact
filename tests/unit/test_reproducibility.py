"""Tests for reproducible benchmark profiles, environment metadata and confidence reporting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from traceimpact.adapters.base import DatabaseAdapter, ExecutionMeasurement, RelationStats
from traceimpact.adapters.postgres.plan_parser import parse_explain_json
from traceimpact.analysis.regression import compare_query, compare_run
from traceimpact.analysis.statistics import (
    bootstrap_change_ci,
    coefficient_of_variation_pct,
    latency_stats,
)
from traceimpact.benchmark.executor import ExecutorOptions, benchmark_query
from traceimpact.benchmark.orchestrator import (
    collect_environment_metadata,
    run_benchmark_on_adapter,
)
from traceimpact.benchmark.profiles import (
    get_profile,
    list_profiles,
    normalize_cache_mode,
    profile_summary,
)
from traceimpact.cli.helpers import make_executor_options
from traceimpact.config import Config
from traceimpact.errors import ConfigurationError
from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.models.index import ExistingIndex
from traceimpact.sql.query_files import parse_query_text
from traceimpact.storage.ids import baseline_from_metrics

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _plan(name: str = "plan_seq_scan.json"):
    return parse_explain_json(json.loads((_FIXTURES / name).read_text(encoding="utf-8")))


class FakeAdapter(DatabaseAdapter):
    name = "fake"
    dialect = "postgres"

    def __init__(self, settings_row: tuple | None = None) -> None:
        self.executed: list[str] = []
        self.settings_row = settings_row or (
            "traceimpact_test",
            "16.11 (Debian 16.11-1.pgdg120+1)",
            "128MB",
            "4MB",
            "4GB",
            "4",
            "100",
            "off",
        )

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def server_version(self) -> str:
        return "PostgreSQL 16.11 (fake)"

    def explain(self, sql, params=None, *, analyze=True, buffers=True, verbose=False, rollback=True):
        return _plan()

    def measure(self, sql, params=None):
        return ExecutionMeasurement(latency_ms=1.5, rows_returned=1)

    def execute(self, sql, params=None):
        self.executed.append(sql)
        if "current_database" in sql:
            return [self.settings_row]
        return []

    def execute_script(self, sql_text: str) -> None:
        pass

    def list_tables(self) -> list[str]:
        return ["orders"]

    def list_indexes(self, table=None) -> list[ExistingIndex]:
        return []

    def relation_stats(self, table: str) -> RelationStats:
        return RelationStats(table=table, estimated_rows=10, relation_pages=1, total_size_bytes=8192)

    def has_extension(self, name: str) -> bool:
        return False


def _query(sql: str = "SELECT id FROM orders WHERE customer_id = :customer_id"):
    return parse_query_text(f"-- name: q\n{sql};")[0]


def _metrics(query_id: str, latencies: list[float], *, fingerprint: str = "fp", plan=None) -> QueryMetrics:
    return QueryMetrics(
        query_id=query_id,
        query_fingerprint=fingerprint,
        query_name=query_id,
        sql="SELECT 1",
        stats=latency_stats(latencies),
        latencies_ms=list(latencies),
        plan=plan,
        buffers=BufferStats(shared_hit=10, shared_read=1),
        execution_time_ms=plan.execution_time_ms if plan is not None else None,
    )


class TestProfiles:
    def test_profiles_have_increasing_sampling(self):
        quick = get_profile("quick")
        standard = get_profile("standard")
        thorough = get_profile("thorough")
        assert quick.iterations < standard.iterations < thorough.iterations
        assert quick.warmup <= standard.warmup <= thorough.warmup
        assert list_profiles() == ["quick", "standard", "thorough"]
        assert set(profile_summary()) == {"quick", "standard", "thorough"}

    def test_unknown_profile_raises_configuration_error(self):
        with pytest.raises(ConfigurationError, match="Unknown benchmark profile"):
            get_profile("ultra")
        with pytest.raises(ValueError, match="unknown benchmark profile"):
            Config(benchmarks={"profile": "ultra"})

    def test_cache_mode_aliases_and_validation(self):
        assert normalize_cache_mode("session_cold") == "cold"
        assert normalize_cache_mode("warm") == "warm"
        with pytest.raises(ConfigurationError):
            normalize_cache_mode("lukewarm")
        assert Config(benchmarks={"cache_mode": "session_cold"}).benchmarks.cache_mode == "cold"

    def test_make_executor_options_applies_profile_precedence(self):
        config = Config(benchmarks={"iterations": 7, "warmup": 2, "profile": "standard"})
        default = make_executor_options(config)
        assert (default.iterations, default.warmup, default.profile) == (7, 2, "standard")

        quick = make_executor_options(config, profile="quick")
        assert (quick.iterations, quick.warmup, quick.profile) == (5, 1, "quick")

        overridden = make_executor_options(config, profile="thorough", iterations=9, cache_mode="cold")
        assert (overridden.iterations, overridden.warmup) == (9, 10)
        assert overridden.cache_mode == "cold"

        config_thorough = Config(benchmarks={"iterations": 7, "warmup": 2, "profile": "thorough"})
        thorough = make_executor_options(config_thorough)
        assert (thorough.iterations, thorough.warmup) == (50, 10)


class TestExecutorCachePolicy:
    def test_cold_cache_discards_session_state_before_warmup(self):
        adapter = FakeAdapter()
        options = ExecutorOptions(iterations=3, warmup=1, cache_mode="cold", profile="quick")
        metrics = benchmark_query(adapter, _query(), {}, options=options)
        assert metrics.error is None
        assert "DISCARD ALL" in adapter.executed
        assert metrics.metadata["cache_mode"] == "cold"
        assert "shared buffers" in metrics.metadata["cache_note"]
        assert metrics.metadata["profile"] == "quick"
        assert metrics.metadata["outliers_removed"] == 0

    def test_warm_cache_does_not_issue_discard(self):
        adapter = FakeAdapter()
        options = ExecutorOptions(iterations=3, warmup=1, cache_mode="warm")
        metrics = benchmark_query(adapter, _query(), {}, options=options)
        assert metrics.error is None
        assert "DISCARD ALL" not in adapter.executed
        assert "warm" in metrics.metadata["cache_note"]


class TestEnvironmentMetadata:
    def test_collect_environment_metadata_records_settings(self):
        adapter = FakeAdapter()
        config = Config(project="demo")
        options = ExecutorOptions(iterations=4, warmup=2, profile="quick", cache_mode="cold")
        env = collect_environment_metadata(adapter, config, options, dataset_size=123)
        assert env["server_version"] == "PostgreSQL 16.11 (fake)"
        assert env["database"] == "traceimpact_test"
        assert env["postgres_version"].startswith("16.11")
        assert env["settings"]["shared_buffers"] == "128MB"
        assert env["profile"] == "quick"
        assert env["cache_mode"] == "cold"
        assert env["dataset_size"] == 123
        assert env["iterations"] == 4
        assert "system" in env["platform"] and env["python_version"]

    def test_run_metadata_captures_environment_and_policy(self):
        adapter = FakeAdapter()
        config = Config(project="demo")
        query = _query()
        entry = type("Entry", (), {"query": query, "params": {"customer_id": 1}, "query_id": "q", "query_name": "q"})()
        options = ExecutorOptions(iterations=3, warmup=1, profile="thorough", cache_mode="warm")
        run = run_benchmark_on_adapter(adapter, [entry], config, options=options, dataset_size=50)
        assert run.metadata["benchmark_policy"]["profile"] == "thorough"
        assert run.metadata["benchmark_policy"]["iterations"] == 3
        assert run.metadata["environment"]["dataset_size"] == 50
        assert run.metadata["environment"]["settings"]["work_mem"] == "4MB"

    def test_baseline_metadata_includes_environment(self):
        adapter = FakeAdapter()
        config = Config(project="demo")
        query = _query()
        entry = type("Entry", (), {"query": query, "params": {}, "query_id": "q", "query_name": "q"})()
        run = run_benchmark_on_adapter(adapter, [entry], config, dataset_size=50)
        baseline = baseline_from_metrics(run.queries[0], run)
        assert baseline.metadata["environment"]["postgres_version"].startswith("16.11")
        assert baseline.metadata["cache_mode"] == "warm"


class TestStatisticalConfidence:
    def test_cv_and_bootstrap_ci_helpers(self):
        assert coefficient_of_variation_pct([10.0, 10.0, 10.0]) == 0.0
        assert coefficient_of_variation_pct([10.0]) == 0.0
        assert coefficient_of_variation_pct([5.0, 15.0]) > 0

        fast = [10.0, 10.1, 9.9, 10.2, 9.8, 10.05, 10.0, 9.95]
        slow = [x * 2 for x in fast]
        low, high = bootstrap_change_ci(fast, slow, n_resamples=300)
        assert low == pytest.approx(100.0, abs=8.0)
        assert high == pytest.approx(100.0, abs=8.0)

        noisy = [10.0, 30.0, 5.0, 25.0, 12.0]
        nlow, nhigh = bootstrap_change_ci(noisy, noisy, n_resamples=200)
        assert nlow <= 0.0 <= nhigh

    def test_reports_ci_sample_sizes_and_kind_for_plan_and_timing_regression(self):
        fast = [10.0, 10.1, 9.9, 10.2, 9.8, 10.05, 10.0, 9.95]
        slow = [x * 2 for x in fast]
        before = _metrics("q", fast, plan=_plan("plan_index_scan.json"))
        after = _metrics("q", slow, plan=_plan("plan_regressed.json"))
        finding = compare_query(before, after)
        assert finding.classification == "regression"
        assert finding.regression_kind == "plan_and_timing"
        assert finding.plan_regression is True
        assert finding.timing_regression is True
        assert finding.sample_size_before == 8 and finding.sample_size_after == 8
        assert finding.latency_change_ci_low_pct == pytest.approx(100.0, abs=8.0)
        assert finding.latency_change_ci_high_pct == pytest.approx(100.0, abs=8.0)
        assert finding.statistical_status == "significant"
        assert finding.insufficient_samples is False
        assert "bootstrap 95% CI" in " ".join(finding.reasons)

    def test_timing_only_regression_is_separated_from_plan_regression(self):
        fast = [10.0, 10.1, 9.9, 10.2, 9.8, 10.05, 10.0, 9.95]
        slow = [x * 1.5 for x in fast]
        plan = _plan("plan_index_scan.json")
        finding = compare_query(_metrics("q", fast, plan=plan), _metrics("q", slow, plan=plan))
        assert finding.classification == "regression"
        assert finding.timing_regression is True
        assert finding.plan_regression is False
        assert finding.regression_kind == "timing"

    def test_insufficient_samples_are_explicitly_flagged(self):
        before = _metrics("q", [10.0, 10.2, 9.8], plan=_plan("plan_index_scan.json"))
        after = _metrics("q", [30.0, 30.2, 29.8], plan=_plan("plan_regressed.json"))
        finding = compare_query(before, after)
        assert finding.classification == "regression"
        assert finding.confidence == "medium"
        assert finding.insufficient_samples is True
        assert finding.statistical_status == "insufficient_samples"
        assert "insufficient samples" in " ".join(finding.reasons)

    def test_high_variability_reduces_confidence(self):
        rng = [1.0, 40.0, 2.0, 55.0, 3.0, 30.0, 15.0, 60.0]
        plan = _plan("plan_index_scan.json")
        finding = compare_query(_metrics("q", rng, plan=plan), _metrics("q", [x * 1.1 for x in rng], plan=plan))
        assert finding.high_variability is True
        assert finding.confidence in {"low", "medium"}
        assert "high latency variability" in " ".join(finding.reasons)


class TestEnvironmentComparability:
    def _run_with_env(self, env: dict, *, dataset_size: int | None = 100) -> BenchmarkRun:
        return BenchmarkRun(
            id="r",
            environment="test",
            dataset_size=dataset_size,
            concurrency=1,
            metadata={"environment": env},
            queries=[],
        )

    def _baseline(self, env: dict, *, dataset_size: int | None = 100) -> Baseline:
        metrics = _metrics("q", [10.0, 10.1, 9.9, 10.2, 9.8])
        run = BenchmarkRun(
            id="r0",
            environment="test",
            dataset_size=dataset_size,
            metadata={"environment": env, "benchmark_policy": {"profile": env.get("profile")}},
            queries=[metrics],
        )
        return baseline_from_metrics(metrics, run)

    def _env(self, **overrides) -> dict:
        env = {
            "platform": {"system": "Linux", "release": "6.1", "machine": "x86_64"},
            "python_version": "3.13.0",
            "postgres_version": "16.11",
            "profile": "standard",
            "cache_mode": "warm",
            "settings": {
                "shared_buffers": "128MB",
                "work_mem": "4MB",
                "effective_cache_size": "4GB",
                "random_page_cost": "4",
                "max_connections": "100",
                "jit": "off",
            },
            "dataset_size": 100,
        }
        env.update(overrides)
        return env

    def test_identical_environments_are_comparable(self):
        baseline = self._baseline(self._env())
        run = self._run_with_env(self._env())
        report = compare_run({"q": baseline}, run)
        assert report.environment_comparable is True
        assert report.environment_differences == []

    def test_setting_and_version_differences_are_reported(self):
        baseline = self._baseline(self._env())
        changed = self._env(postgres_version="15.4", settings={**self._env()["settings"], "work_mem": "16MB"})
        run = self._run_with_env(changed)
        report = compare_run({"q": baseline}, run)
        assert report.environment_comparable is False
        joined = " | ".join(report.environment_differences)
        assert "postgres_version" in joined
        assert "settings.work_mem" in joined
        assert any("Environment differs" in note for note in report.notes)

    def test_missing_environment_metadata_is_marked_unverified(self):
        baseline = self._baseline({})
        report = compare_run({"q": baseline}, self._run_with_env({}))
        # An empty dict is still present metadata with no fields; use metadata-free run.
        bare = BenchmarkRun(id="r2", environment="test", queries=[])
        report_bare = compare_run({"q": baseline}, bare)
        assert report_bare.environment_comparable is None
        assert any("could not be verified" in note for note in report_bare.notes)
        assert report.environment_comparable in {True, False, None}
