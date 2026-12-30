"""Tests for the SQLite metadata store and baseline identity."""

from __future__ import annotations

import pytest

from traceimpact.analysis.statistics import latency_stats
from traceimpact.errors import StorageError
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.models.regression import ComparisonReport
from traceimpact.storage.ids import baseline_from_metrics, compute_baseline_id
from traceimpact.storage.sqlite_store import SQLiteStore, open_store


def make_metrics(query_id: str, p95_values: list[float], *, fingerprint: str = "fp1", plan=None, error=None) -> QueryMetrics:
    latencies = list(p95_values)
    return QueryMetrics(
        query_id=query_id,
        query_fingerprint=fingerprint,
        query_name=query_id,
        sql=f"SELECT '{query_id}'",
        normalized_sql="SELECT %s",
        stats=latency_stats(latencies),
        latencies_ms=latencies,
        plan=plan,
        buffers=BufferStats(shared_hit=10, shared_read=2),
        execution_time_ms=1.5,
        error=error,
    )


def make_run(run_id: str, queries: list[QueryMetrics], **kwargs) -> BenchmarkRun:
    defaults = dict(kind="benchmark", environment="test", git_commit="abc123", git_branch="main")
    defaults.update(kwargs)
    return BenchmarkRun(id=run_id, queries=queries, **defaults)


class TestBaselineIds:
    def test_content_addressed_id_is_deterministic(self):
        kwargs = dict(
            query_id="q1",
            query_fingerprint="fp",
            plan_fingerprint="pf",
            git_commit="c1",
            environment="ci",
            schema_version="v1",
            config_hash="cfg",
        )
        assert compute_baseline_id(**kwargs) == compute_baseline_id(**kwargs)
        assert len(compute_baseline_id(**kwargs)) == 16

    def test_id_changes_when_any_component_changes(self):
        base = dict(
            query_id="q1",
            query_fingerprint="fp",
            plan_fingerprint="pf",
            git_commit="c1",
            environment="ci",
            schema_version="v1",
            config_hash="cfg",
        )
        base_id = compute_baseline_id(**base)
        for key, value in {
            "query_id": "orders_by_customer#2",
            "query_fingerprint": "other",
            "plan_fingerprint": "other",
            "git_commit": "c2",
            "environment": "prod",
            "schema_version": "v2",
            "config_hash": "other",
        }.items():
            changed = {**base, key: value}
            assert compute_baseline_id(**changed) != base_id, key

    def test_parameter_variants_of_same_sql_get_distinct_baselines(self):
        # Two parameter sets share a query fingerprint and plan, but are distinct
        # workload entries and must not overwrite each other's baseline.
        common = dict(
            query_fingerprint="fp",
            plan_fingerprint="pf",
            git_commit="c1",
            environment="ci",
            schema_version=None,
            config_hash="cfg",
        )
        assert compute_baseline_id(query_id="q#1", **common) != compute_baseline_id(query_id="q#2", **common)

    def test_none_components_are_supported(self):
        a = compute_baseline_id(
            query_fingerprint="fp", plan_fingerprint=None, git_commit=None,
            environment=None, schema_version=None, config_hash=None,
        )
        b = compute_baseline_id(
            query_fingerprint="fp", plan_fingerprint="", git_commit="",
            environment="", schema_version="", config_hash="",
        )
        assert a == b

    def test_baseline_from_metrics_copies_metrics_and_run_context(self, plan_factory):
        plan = plan_factory("plan_index_scan.json")
        metrics = make_metrics("q1", [1.0, 2.0, 3.0], plan=plan)
        run = make_run("run-1", [metrics], dataset_size=1000, concurrency=2)
        baseline = baseline_from_metrics(metrics, run)

        assert baseline.query_id == "q1"
        assert baseline.query_fingerprint == "fp1"
        assert baseline.environment == "test"
        assert baseline.git_commit == "abc123"
        assert baseline.git_branch == "main"
        assert baseline.dataset_size == 1000
        assert baseline.concurrency == 2
        assert baseline.plan is not None
        assert baseline.plan_fingerprint == plan.plan_fingerprint()
        assert baseline.stats == metrics.stats
        assert baseline.latencies_ms == [1.0, 2.0, 3.0]
        assert baseline.buffers == metrics.buffers
        assert baseline.metadata["run_id"] == "run-1"
        assert baseline.metadata["iterations"] == metrics.iterations
        assert baseline.id == compute_baseline_id(
            query_id="q1",
            query_fingerprint="fp1",
            plan_fingerprint=baseline.plan_fingerprint,
            git_commit="abc123",
            environment="test",
            schema_version=None,
            config_hash=None,
        )


class TestSQLiteStore:
    @pytest.fixture
    def store(self, tmp_path):
        s = open_store(tmp_path / "meta" / "traceimpact.db")
        yield s
        s.close()

    def test_creates_database_file(self, tmp_path):
        path = tmp_path / "nested" / "dir" / "traceimpact.db"
        s = open_store(path)
        s.close()
        assert path.is_file()

    def test_save_and_get_baseline_roundtrip(self, store, plan_factory):
        metrics = make_metrics("q1", [1.0, 2.0, 3.0], plan=plan_factory("plan_index_scan.json"))
        baseline = baseline_from_metrics(metrics, make_run("r1", [metrics]))

        store.save_baseline(baseline, label="main")
        loaded = store.get_baseline(baseline.id)

        assert loaded is not None
        assert loaded.id == baseline.id
        # Labels are separate memberships; list_baselines() attaches them.
        assert loaded.label is None
        assert store.labels() == {"main": 1}
        assert [b.label for b in store.list_baselines(label="main")] == ["main"]
        assert loaded.query_id == "q1"
        assert loaded.stats.p95_ms == pytest.approx(baseline.stats.p95_ms)
        assert loaded.plan is not None
        assert loaded.plan.plan_fingerprint() == baseline.plan.plan_fingerprint()
        assert loaded.latencies_ms == [1.0, 2.0, 3.0]

    def test_get_missing_baseline_returns_none(self, store):
        assert store.get_baseline("missing") is None

    def test_save_baselines_with_label_replaces_label_membership(self, store):
        m1 = make_metrics("q1", [1.0, 2.0])
        m2 = make_metrics("q2", [3.0, 4.0], fingerprint="fp2")
        run = make_run("r1", [m1, m2])
        first = [baseline_from_metrics(m, run) for m in (m1, m2)]
        store.save_baselines(first, label="main")
        assert store.labels() == {"main": 2}
        assert len(store.list_baselines(label="main")) == 2

        # A new label binding for only q1 replaces the "main" label set.
        m1_new = make_metrics("q1", [1.5, 2.5], plan=None)
        m1_new.latencies_ms = [1.5, 2.5]
        new_baseline = baseline_from_metrics(m1_new, make_run("r2", [m1_new]))
        store.save_baselines([new_baseline], label="main")

        assert store.labels() == {"main": 1}
        labelled = store.list_baselines(label="main")
        assert [b.id for b in labelled] == [new_baseline.id]
        # Old baselines remain addressable by id.
        assert store.get_baseline(first[0].id) is not None

    def test_save_run_as_baselines_skips_failed_queries(self, store):
        ok = make_metrics("ok", [1.0, 2.0])
        failed = make_metrics("bad", [1.0, 2.0], error="boom")
        run = make_run("r1", [ok, failed])
        saved = store.save_run_as_baselines(run, label="main")
        assert [b.query_id for b in saved] == ["ok"]
        assert store.stats()["baselines"] == 1

        all_saved = store.save_run_as_baselines(run, label="all", only_successful=False)
        assert {b.query_id for b in all_saved} == {"ok", "bad"}

    def test_list_baselines_filters(self, store):
        m1 = make_metrics("q1", [1.0, 2.0], fingerprint="fp1")
        m2 = make_metrics("q2", [3.0, 4.0], fingerprint="fp2")
        run = make_run("r1", [m1, m2])
        store.save_baselines([baseline_from_metrics(m, run) for m in (m1, m2)], label="main")

        assert len(store.list_baselines()) == 2
        assert [b.query_name for b in store.list_baselines(query_fingerprint="fp2")] == ["q2"]
        assert len(store.list_baselines(environment="test")) == 2
        assert store.list_baselines(environment="prod") == []
        assert len(store.list_baselines(limit=1)) == 1
        summary = store.list_baselines(query_fingerprint="fp1")[0]
        assert summary.p95_ms == pytest.approx(latency_stats([1.0, 2.0]).p95_ms)
        assert summary.label == "main"

    def test_resolve_baselines_latest_label_id_and_errors(self, store):
        m1 = make_metrics("q1", [1.0, 2.0])
        b1 = store.save_baseline(baseline_from_metrics(m1, make_run("r1", [m1])), label="main")
        m1_v2 = make_metrics("q1", [2.0, 3.0])
        b2 = store.save_baseline(baseline_from_metrics(m1_v2, make_run("r2", [m1_v2], git_commit="def456")), label="main")

        by_id, label = store.resolve_baselines(b1.id)
        assert list(by_id) == ["q1"]
        assert by_id["q1"].id == b1.id
        # A single baseline without an attached label is identified by its id.
        assert label == b1.id

        by_label, label = store.resolve_baselines("main")
        assert label == "main"
        # Later-created baseline wins for the same query id.
        assert by_label["q1"].id == b2.id

        by_latest, label = store.resolve_baselines("latest")
        assert label == "latest"
        assert by_latest["q1"].id == b2.id

        by_none, label = store.resolve_baselines(None)
        assert label == "latest"
        assert by_none["q1"].id == b2.id

        with pytest.raises(StorageError, match="No baseline or label"):
            store.resolve_baselines("does-not-exist")

    def test_resolve_empty_store(self, store):
        assert store.resolve_baselines("latest") == ({}, None)
        assert store.resolve_baselines(None) == ({}, None)

    def test_delete_baseline_and_label(self, store):
        m1 = make_metrics("q1", [1.0, 2.0])
        b1 = store.save_baseline(baseline_from_metrics(m1, make_run("r1", [m1])), label="main")
        m2 = make_metrics("q2", [1.0, 2.0], fingerprint="fp2")
        b2 = store.save_baseline(baseline_from_metrics(m2, make_run("r1", [m1, m2])), label="main")

        assert store.delete_baseline(b1.id) is True
        assert store.get_baseline(b1.id) is None
        assert store.delete_baseline(b1.id) is False
        assert store.labels() == {"main": 1}

        assert store.delete_label("main") == 1
        assert store.labels() == {}
        # The baseline itself survives label deletion.
        assert store.get_baseline(b2.id) is not None
        assert store.get_baseline(b2.id).label is None

    def test_export_and_import_baselines(self, store, tmp_path):
        m1 = make_metrics("q1", [1.0, 2.0])
        m2 = make_metrics("q2", [3.0, 4.0], fingerprint="fp2")
        run = make_run("r1", [m1, m2])
        store.save_baselines([baseline_from_metrics(m, run) for m in (m1, m2)], label="main")

        exported = store.export_baselines(label="main")
        assert len(exported) == 2
        assert {item["query_id"] for item in exported} == {"q1", "q2"}
        assert len(store.export_baselines()) == 2
        assert store.export_baselines(label="missing") == []

        other = open_store(tmp_path / "other.db")
        try:
            count = other.import_baselines(exported, label="imported")
            assert count == 2
            assert other.labels() == {"imported": 2}
            assert other.import_baselines([]) == 0
            with pytest.raises(StorageError, match="Invalid baseline"):
                other.import_baselines([{"id": "x"}])
        finally:
            other.close()

    def test_import_replaces_label_only_when_asked(self, store, tmp_path):
        m1 = make_metrics("q1", [1.0, 2.0])
        exported = [baseline_from_metrics(m1, make_run("r1", [m1])).model_dump(mode="json")]
        m2 = make_metrics("q2", [3.0, 4.0], fingerprint="fp2")
        store.save_baseline(baseline_from_metrics(m2, make_run("r1", [m1, m2])), label="main")
        assert store.labels() == {"main": 1}

        store.import_baselines(exported, label="main", replace_label=False)
        assert store.labels()["main"] == 2

        store.import_baselines(exported, label="main", replace_label=True)
        assert store.labels()["main"] == 1

    def test_runs_and_comparisons_roundtrip(self, store):
        run = make_run("run-1", [make_metrics("q1", [1.0, 2.0])], duration_ms=12.5)
        assert store.save_run(run) == "run-1"
        loaded = store.get_run("run-1")
        assert loaded is not None
        assert loaded.id == "run-1"
        assert loaded.queries[0].query_id == "q1"
        assert store.get_run("missing") is None
        assert [r["id"] for r in store.list_runs()] == ["run-1"]

        report = ComparisonReport(
            id="cmp-1",
            created_at="2026-01-01T00:00:00+00:00",
            baseline_label="main",
            environment="test",
            verdict="fail",
            summary="1 regression",
        )
        assert store.save_comparison(report) == "cmp-1"
        loaded_cmp = store.get_comparison("cmp-1")
        assert loaded_cmp is not None
        assert loaded_cmp.verdict == "fail"
        assert loaded_cmp.baseline_label == "main"
        assert store.get_comparison("missing") is None
        assert [c["id"] for c in store.list_comparisons()] == ["cmp-1"]

    def test_reports_and_stats(self, store):
        rid = store.save_report(kind="report", format="html", path="out/report.html", metadata={"a": 1})
        assert len(rid) == 12
        reports = store.list_reports()
        assert len(reports) == 1
        assert reports[0]["path"] == "out/report.html"
        assert reports[0]["format"] == "html"

        stats = store.stats()
        assert stats == {"baselines": 0, "labels": 0, "runs": 0, "comparisons": 0, "reports": 1}

    def test_context_manager_closes_store(self, tmp_path):
        with SQLiteStore(tmp_path / "ctx.db") as s:
            assert s.stats()["baselines"] == 0

    def test_open_store_error_is_wrapped(self, tmp_path):
        # A directory where the database file should be makes sqlite fail to open.
        target = tmp_path / "dir.db"
        target.mkdir()
        with pytest.raises(StorageError):
            open_store(target)
