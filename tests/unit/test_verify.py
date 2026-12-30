"""Tests for counterfactual fix verification (mocked DB + CLI)."""

from __future__ import annotations

import contextlib
from pathlib import Path

import pytest
from click.testing import CliRunner

from traceimpact.adapters.base import RelationStats
from traceimpact.analysis.statistics import latency_stats
from traceimpact.benchmark.isolation import IsolationInfo
from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.errors import IsolationError
from traceimpact.impact import verify as verify_module
from traceimpact.impact.verify import _external_allowed, _resolve_baseline, verify_fix
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.models.impact import FixCandidate, ImpactRecord, LockProbeResult, VerificationResult
from traceimpact.models.query import Query
from traceimpact.sql.parser import fingerprint_sql
from traceimpact.storage.ids import baseline_from_metrics
from traceimpact.storage.sqlite_store import SQLiteStore

FIX_INDEX = "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at);"


def _query(qid: str, sql: str) -> Query:
    return Query(
        id=qid,
        name=qid,
        sql=sql,
        fingerprint=fingerprint_sql(sql),
        normalized_sql=sql,
    )


def _latencies(value: float) -> list[float]:
    return [value, value + 0.01, value - 0.01, value + 0.02, value - 0.02, value, value + 0.005, value - 0.005]


def _metrics(
    query: Query,
    params,
    latencies: list[float],
    reads: int,
    concurrency: int = 1,
    throughput_qps: float | None = None,
) -> QueryMetrics:
    return QueryMetrics(
        query_id=query.id,
        query_fingerprint=query.fingerprint,
        query_name=query.name,
        sql=query.sql,
        normalized_sql=query.normalized_sql,
        params=dict(params or {}),
        stats=latency_stats(latencies),
        latencies_ms=list(latencies),
        buffers=BufferStats(shared_read=reads, shared_hit=100),
        execution_time_ms=latencies[0],
        iterations=len(latencies),
        concurrency=concurrency,
        throughput_qps=throughput_qps,
    )


class _State:
    def __init__(self, behaviors):
        self.behaviors = behaviors
        self.applied = False
        self.execute_script_calls: list[str] = []
        self.executed: list[tuple[str, dict]] = []
        self.closed = False
        self.connected = False
        self.index_exists = False
        self.relation_size_bytes = 650000
        self.write_cost_result = (10.0, 11.0)
        self.write_cost_error: Exception | None = None
        self.relation_stats_error: Exception | None = None


class _FakeAdapter:
    def __init__(self, state: _State):
        self.state = state

    def connect(self):
        self.state.connected = True

    def close(self):
        self.state.closed = True

    def execute(self, sql, params=None):
        self.state.executed.append((sql, params or {}))
        lowered = sql.lower()
        if "to_regclass" in lowered:
            return [(self.state.index_exists,)]
        if "pg_relation_size" in lowered:
            return [(self.state.relation_size_bytes,)]
        return []

    def execute_script(self, script):
        self.state.execute_script_calls.append(script)
        self.state.applied = True

    def relation_stats(self, table):
        if self.state.relation_stats_error is not None:
            raise self.state.relation_stats_error
        return RelationStats(table=table, estimated_rows=1000, total_size_bytes=8 * 1024 * 1024)

    def measure_write_cost(self, write_sql, index_stmt, iterations=5):
        if self.state.write_cost_error is not None:
            raise self.state.write_cost_error
        return self.state.write_cost_result


class _FakeIsolation:
    mode = "scratch"

    def __init__(self, config, base_dsn):
        self.config = config
        self.base_dsn = base_dsn

    @contextlib.contextmanager
    def session(self):
        yield IsolationInfo(mode="scratch", dsn="postgresql://scratch/db", database="scratch")


def _write_config(root: Path, *, mode: str = "scratch", thresholds: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "queries.sql").write_text(
        "-- name: q1\nSELECT * FROM orders WHERE status = 'paid';\n", encoding="utf-8"
    )
    text = (
        "project: verify-test\n"
        "database:\n"
        "  url: postgresql://postgres@localhost:5432/verify_db\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  iterations: 8\n"
        "  warmup: 0\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        f"  mode: {mode}\n"
        "ci:\n"
        "  baseline: main\n"
        + thresholds
    )
    path = root / "traceimpact.yml"
    path.write_text(text, encoding="utf-8")
    return path


def _patch_verify(monkeypatch, state: _State):
    monkeypatch.setattr(verify_module, "create_isolation", _FakeIsolation)
    monkeypatch.setattr(verify_module, "create_adapter", lambda dsn, **kwargs: _FakeAdapter(state))

    def fake_benchmark(adapter, query, params=None, *, options=None, adapter_factory=None):
        behavior = state.behaviors[query.id]
        phase = "after" if adapter.state.applied else "before"
        latencies, reads = behavior[phase]
        return _metrics(query, params, latencies, reads, concurrency=getattr(options, "concurrency", 1))

    monkeypatch.setattr(verify_module, "benchmark_query", fake_benchmark)


def _save_baseline(store: SQLiteStore, queries: list[Query], behaviors: dict, label: str = "main"):
    metrics = []
    for query in queries:
        latencies, reads = behaviors[query.id]["baseline"]
        metrics.append(_metrics(query, {}, latencies, reads))
    run = BenchmarkRun(
        id="baseline-run",
        kind="benchmark",
        environment="verify-test",
        git_branch="main",
        git_commit="base123",
        queries=metrics,
    )
    for item in metrics:
        store.save_baseline(baseline_from_metrics(item, run), label=label)


def _setup(tmp_path, monkeypatch, behaviors, *, mode: str = "scratch", with_baseline: bool = True, thresholds: str = ""):
    root = tmp_path / "proj"
    config_path = _write_config(root, mode=mode, thresholds=thresholds)
    config = load_config(str(config_path))
    queries = [
        _query("q1", "SELECT * FROM orders WHERE status = 'paid'"),
        _query("q2", "SELECT * FROM orders WHERE customer_id = 1"),
    ]
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    if with_baseline:
        _save_baseline(store, queries, behaviors)
    state = _State(behaviors)
    _patch_verify(monkeypatch, state)
    return config, queries, store, state


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def test_external_allowed_only_for_reversible_index_or_analyze():
    assert _external_allowed(FIX_INDEX) == (True, ["idx_orders_status_created_at"])
    assert _external_allowed("ANALYZE orders;") == (True, [])
    assert _external_allowed("ALTER TABLE orders ADD COLUMN x int;")[0] is False
    assert _external_allowed("DROP INDEX idx_x;")[0] is False
    assert _external_allowed("") == (False, [])
    assert _external_allowed(FIX_INDEX + "\nANALYZE orders;") == (True, ["idx_orders_status_created_at"])


def test_resolve_baseline_prefers_expanded_query_id_then_base_then_fingerprint():
    q = _query("order_history", "SELECT * FROM orders")
    baseline_base = type(
        "B",
        (),
        {"query_id": "order_history", "query_fingerprint": q.fingerprint},
    )()
    baseline_other = type("B", (), {"query_id": "other", "query_fingerprint": q.fingerprint})()
    metrics = _metrics(q.model_copy(update={"id": "order_history#2"}), {}, _latencies(1.0), 10)
    assert _resolve_baseline({"a": baseline_other, "b": baseline_base}, q, metrics) is baseline_base
    assert _resolve_baseline({"a": baseline_other}, q, metrics) is baseline_other
    assert _resolve_baseline({}, q, metrics) is None


# ---------------------------------------------------------------------------
# Verification verdicts
# ---------------------------------------------------------------------------


def test_verify_resolves_regression_and_persists(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    try:
        # Store an impact and candidate so candidate metadata is resolved.
        impact = ImpactRecord(
            id="impact-1",
            project="verify-test",
            affected_queries=[{"query_id": "q1", "priority": "critical"}],
            fix_candidates=[
                FixCandidate(
                    id="impact-1-restore_index",
                    kind="restore_index",
                    title="Restore composite index",
                    sql=FIX_INDEX,
                    target_queries=["q1"],
                    migration_file="migrations/002.sql",
                )
            ],
        )
        store.save_impact(impact)

        result = verify_fix(
            config,
            queries,
            fix_candidate_id="impact-1-restore_index",
            impact_id="impact-1",
            store=store,
        )
        assert result.verdict == "resolved"
        assert result.resolved is True
        assert result.isolated is True
        assert result.isolation_mode == "scratch"
        assert result.baseline_label == "main"
        assert result.fix_title == "Restore composite index"
        assert result.migration_file == "migrations/002.sql"
        assert result.residual_regressions == []
        assert result.introduced_regressions == []
        assert result.read_improved is True
        assert state.execute_script_calls == [FIX_INDEX]
        assert state.connected and state.closed

        # Only q1 was targeted by the candidate.
        assert [q.query_id for q in result.queries] == ["q1"]
        q1 = result.queries[0]
        assert q1.resolved is True
        assert q1.latency_before_ms > q1.latency_after_ms
        assert q1.buffer_read_before == 400 and q1.buffer_read_after == 10
        assert result.metadata["counts"]["resolved"] == 1
        assert result.metadata["before_regressions"] == ["q1"]
        assert "resolved 1 regression" in result.summary
        assert "isolated 'scratch' environment" in " ".join(result.notes)

        # Persisted verification updates the candidate status.
        stored = store.get_verification(result.id)
        assert stored is not None and stored.verdict == "resolved"
        candidate = store.get_fix_candidate("impact-1-restore_index")
        assert candidate.status == "verified_resolved"
        assert candidate.verification_id == result.id
        reloaded = store.get_impact("impact-1")
        assert reloaded.fix_candidates[0].status == "verified_resolved"
    finally:
        store.close()


def test_verify_partially_resolved_and_not_resolved(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(8.0), 400)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)
    try:
        partial = verify_fix(config, queries, fix_sql=FIX_INDEX, store=store, persist=False)
        assert partial.verdict == "partially_resolved"
        assert partial.resolved is False
        assert partial.residual_regressions == ["q2"]
        assert partial.metadata["counts"]["resolved"] == 1
        assert partial.metadata["counts"]["residual"] == 1
        assert "resolved 1 of 2 regression(s); 1 remain" in partial.summary

        not_resolved = verify_fix(
            config, queries, fix_sql=FIX_INDEX, target_query_ids=["q2"], store=store, persist=False
        )
        assert not_resolved.verdict == "not_resolved"
        assert not_resolved.residual_regressions == ["q2"]
        assert "did not resolve" in not_resolved.summary
    finally:
        store.close()


def test_verify_introduced_regression_is_worse(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(8.0), 400)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)
    try:
        result = verify_fix(config, queries, fix_sql=FIX_INDEX, store=store, persist=False)
        assert result.verdict == "worse"
        assert result.resolved is False
        assert result.introduced_regressions == ["q2"]
        assert "made performance worse" in result.summary
        q2 = result.query_results()["q2"]
        assert q2.introduced_regression is True
    finally:
        store.close()


def test_verify_residual_regression_reports_baseline_context_not_only_direct_delta(tmp_path, monkeypatch):
    # The fix improves latency a lot (30 ms -> 14 ms) but the query remains
    # 40% slower than the 10 ms baseline: the verdict is not_resolved, and the
    # query result must say both what the fix did and why it is still residual.
    behaviors = {
        "q1": {
            "baseline": (_latencies(10.0), 10),
            "before": (_latencies(30.0), 400),
            "after": (_latencies(14.0), 10),
        },
        "q2": {
            "baseline": (_latencies(10.0), 10),
            "before": (_latencies(10.0), 10),
            "after": (_latencies(10.0), 10),
        },
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)
    try:
        result = verify_fix(
            config, queries, fix_sql=FIX_INDEX, target_query_ids=["q1"], store=store, persist=False
        )
        assert result.verdict == "not_resolved"
        assert result.residual_regressions == ["q1"]
        q1 = result.query_results()["q1"]
        assert q1.classification == "regression"
        assert q1.latency_before_ms > q1.latency_after_ms  # direct pre/post fix measurement
        assert q1.latency_change_pct < 0
        joined = " | ".join(q1.reasons)
        assert "p95 latency decreased" in joined
        assert "compared with baseline:" in joined
        assert "p95 latency increased" in joined
        assert q1.diagnosis_root_cause == "latency_only"
        assert "regressed" in q1.diagnosis_summary
    finally:
        store.close()


def test_verify_without_baseline_is_inconclusive(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors, with_baseline=False)
    try:
        result = verify_fix(config, queries, fix_sql=FIX_INDEX, store=store, persist=False)
        assert result.verdict == "inconclusive"
        assert result.resolved is False
        assert any("No matching stored baselines" in note for note in result.notes)
        assert any("Direct before/after measurements improved" in note for note in result.notes)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Safety: external targets and apply failures
# ---------------------------------------------------------------------------


def test_verify_requires_isolation_or_explicit_external_authorization(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors, mode="none")
    try:
        with pytest.raises(IsolationError, match="requires isolation"):
            verify_fix(config, queries, fix_sql=FIX_INDEX, store=store, persist=False)
        assert state.execute_script_calls == []

        with pytest.raises(IsolationError, match="only supports reversible CREATE INDEX or ANALYZE"):
            verify_fix(
                config,
                queries,
                fix_sql="ALTER TABLE orders ADD COLUMN note text;",
                allow_external=True,
                store=store,
                persist=False,
            )
        assert state.execute_script_calls == []
    finally:
        store.close()


def test_verify_external_creates_and_drops_test_index(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors, mode="none")
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            allow_external=True,
            store=store,
            persist=False,
        )
        assert result.verdict == "resolved"
        assert result.isolated is False
        assert result.isolation_mode == "none"
        assert state.execute_script_calls == [FIX_INDEX]
        drops = [sql for sql, _ in state.executed if sql.upper().startswith("DROP INDEX")]
        assert drops == ['DROP INDEX IF EXISTS "idx_orders_status_created_at"']
        assert any("Dropped test index 'idx_orders_status_created_at'" in note for note in result.notes)
    finally:
        store.close()


def test_verify_external_refuses_preexisting_index(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors, mode="none")
    state.index_exists = True
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            allow_external=True,
            store=store,
            persist=False,
        )
        assert result.verdict == "inconclusive"
        assert result.resolved is False
        assert state.execute_script_calls == []
        assert not any(sql.upper().startswith("DROP INDEX") for sql, _ in state.executed)
        assert any("already exists on the external target" in note for note in result.notes)
    finally:
        store.close()


def test_verify_apply_error_is_inconclusive_and_still_cleans_up(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors, mode="none")

    def failing_script(script):
        raise RuntimeError("duplicate key value violates unique constraint")

    monkeypatch.setattr(_FakeAdapter, "execute_script", lambda self, script: failing_script(script))
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            allow_external=True,
            store=store,
            persist=False,
        )
        assert result.verdict == "inconclusive"
        assert result.resolved is False
        assert any("Applying fix failed" in note for note in result.notes)
        assert state.closed
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Trade-offs: write cost, storage, concurrency
# ---------------------------------------------------------------------------


def test_verify_measures_write_cost_storage_and_concurrency(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            write_sql="INSERT INTO orders (id) VALUES (1)",
            write_iterations=2,
            concurrency=2,
            store=store,
            persist=False,
        )
        assert result.verdict == "resolved"
        assert result.write_cost.measured is True
        assert result.write_cost.before_ms == 10.0
        assert result.write_cost.after_ms == 11.0
        assert result.write_cost.overhead_pct == 10.0
        assert result.write_cost.write_sql == "INSERT INTO orders (id) VALUES (1)"
        assert any("Write cost increased 10.0%" in item for item in result.tradeoffs)

        assert len(result.storage_costs) == 1
        storage = result.storage_costs[0]
        assert storage.index_name == "idx_orders_status_created_at"
        assert storage.table == "orders"
        assert storage.actual_mb == 0.62
        assert storage.estimated_mb is not None and storage.estimated_mb > 0
        assert any("actual size 0.620 MB" in item for item in result.tradeoffs)
        assert any("estimated" in item for item in result.tradeoffs)

        assert result.concurrency_cost.concurrency == 2
        assert result.concurrency_cost.measured is True
        assert result.concurrency_cost.before_p95_ms is not None
        assert result.concurrency_cost.after_p95_ms is not None
        assert result.concurrency_cost.latency_change_pct is not None
        assert result.concurrency_cost.notes
        assert any("Concurrency=2" in item for item in result.tradeoffs)
    finally:
        store.close()


def test_verify_write_cost_failure_and_no_write_sql_are_explained(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    try:
        result = verify_fix(config, queries, fix_sql=FIX_INDEX, target_query_ids=["q1"], store=store, persist=False)
        assert result.write_cost.measured is False
        assert any("Write cost was not measured empirically" in item for item in result.tradeoffs)
        assert any("Concurrency cost was not probed" in item for item in result.tradeoffs)

        state.write_cost_error = RuntimeError("permission denied")
        state.relation_stats_error = RuntimeError("no stats")
        state.relation_size_bytes = 0
        failed = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            write_sql="INSERT INTO orders (id) VALUES (1)",
            store=store,
            persist=False,
        )
        assert failed.write_cost.measured is False
        assert any("Write-cost measurement failed: permission denied" in n for n in failed.write_cost.notes)
        assert failed.storage_costs[0].estimated_mb is None
        assert failed.storage_costs[0].actual_mb == 0.0
    finally:
        store.close()


def test_verify_input_validation_and_fix_file(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)
    try:
        from traceimpact.errors import BenchmarkError

        with pytest.raises(BenchmarkError, match="No fix SQL provided"):
            verify_fix(config, queries, store=store, persist=False)
        with pytest.raises(BenchmarkError, match="Fix file not found"):
            verify_fix(config, queries, fix_file="missing.sql", store=store, persist=False)
        with pytest.raises(BenchmarkError, match="No queries selected"):
            verify_fix(config, queries, fix_sql=FIX_INDEX, target_query_ids=["nope"], store=store, persist=False)

        fix_path = tmp_path / "fix.sql"
        fix_path.write_text(FIX_INDEX + "\n", encoding="utf-8")
        result = verify_fix(
            config, queries, fix_file=str(fix_path), target_query_ids=["q1"], store=store, persist=False
        )
        assert result.fix_title == "Fix from fix.sql"
        assert result.verdict == "resolved"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_verify_missing_fix_and_missing_candidate(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    config_path = _write_config(root)
    runner = CliRunner()
    missing_fix = runner.invoke(cli, ["verify", "--config", str(config_path)])
    assert missing_fix.exit_code != 0
    missing_candidate = runner.invoke(
        cli, ["verify", "--config", str(config_path), "--candidate", "does-not-exist"]
    )
    assert missing_candidate.exit_code != 0


def test_cli_verify_exit_codes_and_json_output(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    config_path = _write_config(root)
    monkeypatch.chdir(root)
    calls = []

    def fake_verify_fix(config, queries, **kwargs):
        calls.append(kwargs)
        verdict = kwargs.pop("_verdict", None)
        return VerificationResult(
            id="verif-cli",
            project="verify-test",
            verdict=verdict or "resolved",
            resolved=(verdict or "resolved") == "resolved",
            summary="summary text",
            fix_title="Inline fix",
            fix_sql="ANALYZE orders;",
        )

    monkeypatch.setattr("traceimpact.cli.commands.verify.verify_fix", fake_verify_fix)
    runner = CliRunner()

    out_file = tmp_path / "verify.json"
    ok = runner.invoke(
        cli,
        [
            "verify",
            "--config",
            str(config_path),
            "--sql",
            "ANALYZE orders",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert ok.exit_code == 0, ok.output
    assert out_file.is_file()
    assert '"verdict": "resolved"' in out_file.read_text(encoding="utf-8")
    assert calls[-1]["persist"] is True

    # partially_resolved / not_resolved / worse raise exit code 10.
    for verdict in ("partially_resolved", "not_resolved", "worse"):
        monkeypatch.setattr(
            "traceimpact.cli.commands.verify.verify_fix",
            lambda config, queries, _v=verdict, **kwargs: VerificationResult(
                id="v", project="verify-test", verdict=_v, resolved=False, summary="s", fix_sql="ANALYZE orders;"
            ),
        )
        failed = runner.invoke(
            cli,
            ["verify", "--config", str(config_path), "--sql", "ANALYZE orders", "--no-save"],
        )
        assert failed.exit_code == 10, (verdict, failed.output)
        assert calls[-1] is not None

    # inconclusive still exits 0 but can be inspected.
    monkeypatch.setattr(
        "traceimpact.cli.commands.verify.verify_fix",
        lambda config, queries, **kwargs: VerificationResult(
            id="v", project="verify-test", verdict="inconclusive", summary="s", fix_sql="ANALYZE orders;"
        ),
    )
    inconclusive = runner.invoke(
        cli, ["verify", "--config", str(config_path), "--sql", "ANALYZE orders", "--no-save"]
    )
    assert inconclusive.exit_code == 0, inconclusive.output


# ---------------------------------------------------------------------------
# Stage 3: multi-fix composition, lock probe and throughput
# ---------------------------------------------------------------------------


def _seed_composed_impact(store: SQLiteStore, *, conflicting: bool = False) -> None:
    second_sql = (
        "CREATE UNIQUE INDEX idx_orders_status_created_at ON orders (status, created_at);"
        if conflicting
        else "ANALYZE orders;"
    )
    store.save_impact(
        ImpactRecord(
            id="impact-compose",
            project="verify-test",
            affected_queries=[{"query_id": "q1", "priority": "critical"}],
            fix_candidates=[
                FixCandidate(
                    id="c1",
                    kind="restore_index",
                    title="Restore composite index",
                    sql=FIX_INDEX,
                    target_queries=["q1"],
                ),
                FixCandidate(
                    id="c2",
                    kind="create_index" if conflicting else "analyze",
                    title="Conflicting index" if conflicting else "Refresh statistics",
                    sql=second_sql,
                    target_queries=["q2"],
                ),
            ],
        )
    )


def test_verify_composes_candidates_and_updates_all_statuses(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    try:
        _seed_composed_impact(store)
        result = verify_fix(
            config,
            queries,
            fix_candidate_ids=["c1", "c2"],
            impact_id="impact-compose",
            store=store,
        )
        expected_sql = FIX_INDEX + "\nANALYZE orders;"
        assert result.fix_candidate_id is None
        assert result.fix_candidate_ids == ["c1", "c2"]
        assert result.impact_id == "impact-compose"
        assert result.composition is not None
        assert result.composition.compatible is True
        assert [m.candidate_id for m in result.composition.members] == ["c1", "c2"]
        assert result.composition.combined_sql == expected_sql + "\n"
        assert result.composition.target_queries == ["q1", "q2"]
        assert result.fix_sql == expected_sql
        assert result.fix_title == "Composed fix (2 candidate(s))"
        assert state.execute_script_calls == [expected_sql]
        # Target queries are the union of both candidates' targets.
        assert [q.query_id for q in result.queries] == ["q1", "q2"]
        assert result.verdict == "resolved"
        assert result.resolved is True
        assert result.metadata["counts"]["resolved"] == 1
        assert "resolved 1 regression" in result.summary

        # Persisted verification updates every composed candidate.
        stored = store.get_verification(result.id)
        assert stored is not None
        assert stored.composition is not None
        assert stored.fix_candidate_ids == ["c1", "c2"]
        for cid in ("c1", "c2"):
            candidate = store.get_fix_candidate(cid)
            assert candidate.status == "verified_resolved"
            assert candidate.verification_id == result.id
        reloaded = store.get_impact("impact-compose")
        assert {c.id: c.status for c in reloaded.fix_candidates} == {
            "c1": "verified_resolved",
            "c2": "verified_resolved",
        }
    finally:
        store.close()


def test_verify_refuses_incompatible_composition_and_missing_member(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    try:
        _seed_composed_impact(store, conflicting=True)
        from traceimpact.errors import BenchmarkError

        with pytest.raises(BenchmarkError, match="cannot be composed"):
            verify_fix(
                config,
                queries,
                fix_candidate_ids=["c1", "c2"],
                store=store,
                persist=False,
            )
        assert state.execute_script_calls == []

        with pytest.raises(BenchmarkError, match="Fix candidate 'missing' not found"):
            verify_fix(
                config,
                queries,
                fix_candidate_ids=["c1", "missing"],
                store=store,
                persist=False,
            )
        assert state.execute_script_calls == []
    finally:
        store.close()


def test_verify_lock_probe_disabled_skips_probing(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)
    calls = []

    def fake_probe(adapter, risks):
        calls.append(risks)
        raise AssertionError("lock probe must not run when disabled")

    monkeypatch.setattr(verify_module, "probe_ddl_lock_contention", fake_probe)
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            lock_probe=False,
            store=store,
            persist=False,
        )
        assert calls == []
        assert result.verdict == "resolved"
        assert result.lock_probe.measured is False
        assert result.lock_probe.notes == []
        assert result.lock_risks and result.lock_risks[0].operation == "create_index"
        assert not any("Lock probe" in item for item in result.tradeoffs)
        assert not any("DDL lock contention probe" in item for item in result.tradeoffs)
    finally:
        store.close()


def test_verify_external_target_skips_lock_probe(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors, mode="none")
    calls = []
    monkeypatch.setattr(
        verify_module,
        "probe_ddl_lock_contention",
        lambda adapter, risks: calls.append(risks) or LockProbeResult(measured=True),
    )
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            allow_external=True,
            store=store,
            persist=False,
        )
        assert calls == []
        assert result.isolated is False
        assert result.lock_probe.measured is False
        assert any("DDL lock contention probe was skipped on the external target." in item for item in result.tradeoffs)
    finally:
        store.close()


def test_verify_measured_lock_probe_and_rendering(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)
    seen = []

    def fake_probe(adapter, risks):
        seen.append((adapter, risks))
        return LockProbeResult(
            measured=True,
            contended=["CREATE INDEX idx_orders_status_created_at waited on a concurrent writer."],
            not_contended=["ANALYZE orders did not wait."],
            notes=["Probe held a ROW EXCLUSIVE lock for 200 ms."],
        )

    monkeypatch.setattr(verify_module, "probe_ddl_lock_contention", fake_probe)
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX + "\nANALYZE orders;",
            target_query_ids=["q1"],
            store=store,
            persist=False,
        )
        assert result.verdict == "resolved"
        assert len(seen) == 1
        adapter, risks = seen[0]
        assert adapter.state is state
        assert {risk.operation for risk in risks} == {"create_index", "analyze"}
        assert result.lock_probe.measured is True
        assert result.lock_probe.contended == [
            "CREATE INDEX idx_orders_status_created_at waited on a concurrent writer."
        ]
        assert result.lock_probe.not_contended == ["ANALYZE orders did not wait."]
        assert any(
            "Lock probe: CREATE INDEX idx_orders_status_created_at waited on a concurrent writer."
            in item
            for item in result.tradeoffs
        )
        assert "Probe held a ROW EXCLUSIVE lock for 200 ms." in result.tradeoffs
        # High-risk DDL statements also surface as trade-offs.
        assert any("Lock risk (high) for create_index on 'orders': SHARE blocks writes." in item for item in result.tradeoffs)

        # Rendering includes lock risks, probe observations and trade-offs.
        import io

        from rich.console import Console

        from traceimpact.cli.commands import verify as verify_cli

        buffer = io.StringIO()
        monkeypatch.setattr(
            verify_cli,
            "console",
            Console(file=buffer, width=220, force_terminal=False, color_system=None, legacy_windows=False),
        )
        verify_cli.render_verification(result)
        rendered = buffer.getvalue()
        assert "DDL lock / rewrite risk" in rendered
        assert "create_index" in rendered
        assert "SHARE" in rendered
        assert "DDL lock probe" in rendered
        assert "contended: CREATE INDEX idx_orders_status_created_at waited on a concurrent writer." in rendered
        assert "not contended: ANALYZE orders did not wait." in rendered
        assert "Probe held a ROW EXCLUSIVE lock for 200 ms." in rendered
        assert "Trade-offs" in rendered
    finally:
        store.close()


def test_verify_lock_probe_failure_is_reported_without_failing_verification(tmp_path, monkeypatch):
    behaviors = {
        "q1": {"baseline": (_latencies(1.0), 10), "before": (_latencies(8.0), 400), "after": (_latencies(1.0), 10)},
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, _ = _setup(tmp_path, monkeypatch, behaviors)

    def failing_probe(adapter, risks):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(verify_module, "probe_ddl_lock_contention", failing_probe)
    try:
        result = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            store=store,
            persist=False,
        )
        assert result.verdict == "resolved"
        assert result.lock_probe.measured is False
        assert result.lock_probe.notes == ["DDL lock probe failed: probe exploded"]
        assert any("DDL lock probe failed: probe exploded" in item for item in result.tradeoffs)
    finally:
        store.close()


def test_verify_concurrency_throughput_regression_and_recovery(tmp_path, monkeypatch):
    behaviors = {
        "q1": {
            "baseline": (_latencies(1.0), 10),
            "before": (_latencies(8.0), 400),
            "after": (_latencies(1.0), 10),
            "before_qps": 200.0,
            "after_qps": 100.0,
        },
        "q2": {"baseline": (_latencies(1.0), 10), "before": (_latencies(1.0), 10), "after": (_latencies(1.0), 10)},
    }
    config, queries, store, state = _setup(tmp_path, monkeypatch, behaviors)

    def fake_benchmark(adapter, query, params=None, *, options=None, adapter_factory=None):
        behavior = state.behaviors[query.id]
        phase = "after" if adapter.state.applied else "before"
        concurrency = getattr(options, "concurrency", 1)
        latencies, reads = behavior[phase]
        qps = behavior.get(f"{phase}_qps") if concurrency > 1 else None
        return _metrics(query, params, latencies, reads, concurrency=concurrency, throughput_qps=qps)

    monkeypatch.setattr(verify_module, "benchmark_query", fake_benchmark)
    try:
        regressed = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            concurrency=2,
            store=store,
            persist=False,
        )
        assert regressed.verdict == "resolved"
        conc = regressed.concurrency_cost
        assert conc.measured is True
        assert conc.concurrency == 2
        assert conc.before_throughput_qps == 200.0
        assert conc.after_throughput_qps == 100.0
        assert conc.throughput_change_pct == -50.0
        assert conc.throughput_regressed is True
        assert any(
            "throughput changed from 200.00 qps to 100.00 qps (-50.0%)" in note for note in conc.notes
        )
        assert any("Throughput regressed by more than 20% under concurrency." in note for note in conc.notes)
        assert any("throughput changed from 200.00 qps to 100.00 qps (-50.0%)" in item for item in regressed.tradeoffs)

        # Improving throughput under concurrency is not flagged as a regression.
        state.behaviors["q1"]["after_qps"] = 300.0
        state.applied = False
        improved = verify_fix(
            config,
            queries,
            fix_sql=FIX_INDEX,
            target_query_ids=["q1"],
            concurrency=2,
            store=store,
            persist=False,
        )
        conc2 = improved.concurrency_cost
        assert conc2.before_throughput_qps == 200.0
        assert conc2.after_throughput_qps == 300.0
        assert conc2.throughput_change_pct == 50.0
        assert conc2.throughput_regressed is False
        assert not any("Throughput regressed" in note for note in conc2.notes)
    finally:
        store.close()
