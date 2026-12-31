"""Tests for benchmark execution, orchestration, seeding safety and write-cost heuristics.

The real PostgreSQL paths are exercised in ``tests/integration``; these tests
use a small in-memory adapter double to verify control flow and, critically,
the safety rule that a non-isolated target is never migrated or seeded unless
explicitly requested.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from traceimpact.adapters.base import DatabaseAdapter, ExecutionMeasurement, RelationStats
from traceimpact.benchmark.executor import (
    ExecutorOptions,
    benchmark_query,
    bind_sql,
    summarize_latencies,
)
from traceimpact.benchmark.isolation import IsolationInfo
from traceimpact.benchmark.orchestrator import (
    QueryEntry,
    expand_queries,
    run_benchmark,
    run_benchmark_on_adapter,
)
from traceimpact.benchmark.seeding import apply_migrations, apply_seed, migration_files
from traceimpact.benchmark.write_cost import (
    apply_heuristic_write_cost,
    estimate_storage_mb,
    summarise_write_cost,
)
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError
from traceimpact.adapters.postgres.plan_parser import parse_explain_json
from traceimpact.models.index import ExistingIndex, IndexRecommendation
from traceimpact.sql.query_files import parse_query_text

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _plan_fixture(name: str):
    return parse_explain_json(json.loads((_FIXTURES / name).read_text(encoding="utf-8")))


class FakeAdapter(DatabaseAdapter):
    """In-memory adapter recording every interaction for assertions."""

    name = "fake"
    dialect = "postgres"

    def __init__(
        self,
        *,
        dsn: str = "postgresql://fake/db",
        latency_ms: float = 2.0,
        rows_returned: int = 3,
        plan=None,
        explain_error: Exception | None = None,
        measure_error: Exception | None = None,
    ) -> None:
        self.dsn = dsn
        self.latency_ms = latency_ms
        self.rows_returned = rows_returned
        self.plan = plan or _plan_fixture("plan_seq_scan.json")
        self.explain_error = explain_error
        self.measure_error = measure_error
        self.connected = False
        self.closed = False
        self.explain_calls: list[tuple[str, dict | None, dict]] = []
        self.measure_calls: list[tuple[str, dict | None]] = []
        self.executed: list[tuple[str, dict | None]] = []
        self.scripts: list[str] = []

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.closed = True

    def server_version(self) -> str:
        return "16.4 (fake)"

    def explain(self, sql, params=None, *, analyze=True, buffers=True, verbose=False, rollback=True):
        self.explain_calls.append((sql, params, {"analyze": analyze, "buffers": buffers, "rollback": rollback}))
        if self.explain_error is not None:
            raise self.explain_error
        return self.plan

    def measure(self, sql, params=None) -> ExecutionMeasurement:
        self.measure_calls.append((sql, params))
        if self.measure_error is not None:
            raise self.measure_error
        return ExecutionMeasurement(latency_ms=self.latency_ms, rows_returned=self.rows_returned)

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        return []

    def execute_script(self, sql_text: str) -> None:
        self.scripts.append(sql_text)

    def list_tables(self) -> list[str]:
        return ["orders", "products"]

    def list_indexes(self, table=None) -> list[ExistingIndex]:
        return []

    def relation_stats(self, table: str) -> RelationStats:
        return RelationStats(table=table, estimated_rows=1000, relation_pages=10, total_size_bytes=81920)

    def has_extension(self, name: str) -> bool:
        return False


def make_query(sql: str = "SELECT id FROM orders WHERE customer_id = :customer_id"):
    return parse_query_text(f"-- name: q\n{sql};")[0]


class TestExecutor:
    def test_bind_sql_rewrites_named_placeholders(self):
        query = make_query("SELECT id FROM orders WHERE customer_id = :customer_id AND status = :status")
        assert bind_sql(query, {"customer_id": 1}) == (
            "SELECT id FROM orders WHERE customer_id = %(customer_id)s AND status = %(status)s"
        )

    def test_benchmark_query_collects_latencies_plan_and_buffers(self):
        adapter = FakeAdapter(latency_ms=2.5, rows_returned=3)
        query = make_query()
        options = ExecutorOptions(iterations=6, warmup=2, capture_plan=True, capture_buffers=True)

        metrics = benchmark_query(adapter, query, {"customer_id": 7}, options=options)

        assert metrics.error is None
        assert metrics.query_id == "q"
        assert metrics.query_fingerprint == query.fingerprint
        assert metrics.params == {"customer_id": 7}
        assert metrics.iterations == 6 and metrics.warmup == 2
        assert len(metrics.latencies_ms) == 6
        assert metrics.stats.count == 6
        assert metrics.stats.p95_ms == pytest.approx(2.5)
        assert metrics.throughput_qps == pytest.approx(6 / (6 * 2.5 / 1000.0), rel=1e-3)
        assert metrics.plan is not None
        assert metrics.execution_time_ms == adapter.plan.execution_time_ms
        assert metrics.buffers is not None
        assert metrics.buffers.shared_read == 180
        assert metrics.buffers.shared_hit == 5
        assert metrics.rows_returned == 3  # from the last measured execution
        assert metrics.metadata["raw_samples"] == 6
        assert metrics.metadata["trimmed_samples"] == 6

        # EXPLAIN ANALYZE is always requested with rollback semantics and named params.
        (sql, params, flags) = adapter.explain_calls[0]
        assert sql == "SELECT id FROM orders WHERE customer_id = %(customer_id)s"
        assert params == {"customer_id": 7}
        assert flags == {"analyze": True, "buffers": True, "rollback": True}
        # 2 warmup + 6 measured executions.
        assert len(adapter.measure_calls) == 8
        assert adapter.measure_calls[0] == (sql, {"customer_id": 7})

    def test_none_params_are_dropped_from_bound_parameters(self):
        adapter = FakeAdapter()
        query = make_query("SELECT id FROM orders WHERE customer_id = :customer_id AND note = :note")
        benchmark_query(
            adapter,
            query,
            {"customer_id": 1, "note": None},
            options=ExecutorOptions(iterations=1, warmup=0, capture_plan=False),
        )
        # capture_plan=False skips explain; measure still receives the non-null params.
        assert adapter.explain_calls == []
        assert adapter.measure_calls == [("SELECT id FROM orders WHERE customer_id = %(customer_id)s AND note = %(note)s", {"customer_id": 1})]

    def test_plan_capture_disabled(self):
        adapter = FakeAdapter()
        metrics = benchmark_query(
            adapter,
            make_query(),
            options=ExecutorOptions(iterations=2, warmup=0, capture_plan=False, capture_buffers=False),
        )
        assert metrics.plan is None
        assert metrics.buffers is None
        assert metrics.stats.count == 2
        assert adapter.explain_calls == []

    def test_syntax_error_in_explain_is_surfaced_without_measuring(self):
        adapter = FakeAdapter(explain_error=RuntimeError('syntax error at or near "FROM"'))
        metrics = benchmark_query(adapter, make_query(), options=ExecutorOptions(iterations=3, warmup=1))
        assert metrics.error is not None and "syntax error" in metrics.error
        assert metrics.latencies_ms == []
        assert metrics.stats.count == 0
        assert adapter.measure_calls == []
        assert "plan_error" in metrics.metadata

    def test_non_fatal_plan_error_still_measures(self):
        adapter = FakeAdapter(explain_error=RuntimeError("canceling statement due to statement timeout"))
        metrics = benchmark_query(adapter, make_query(), options=ExecutorOptions(iterations=3, warmup=0))
        assert metrics.error is None
        assert metrics.plan is None
        assert metrics.stats.count == 3
        assert "plan_error" in metrics.metadata
        assert len(adapter.measure_calls) == 3

    def test_measure_error_is_reported(self):
        adapter = FakeAdapter(measure_error=RuntimeError("connection lost"))
        metrics = benchmark_query(
            adapter, make_query(), options=ExecutorOptions(iterations=3, warmup=1, capture_plan=False)
        )
        assert metrics.error == "connection lost"
        assert metrics.latencies_ms == []
        assert len(adapter.measure_calls) == 1  # failed during warmup

    def test_concurrency_requires_adapter_factory(self):
        adapter = FakeAdapter()
        metrics = benchmark_query(
            adapter,
            make_query(),
            options=ExecutorOptions(iterations=4, warmup=0, concurrency=2, capture_plan=False),
        )
        assert metrics.error is not None
        assert "adapter_factory is required" in metrics.error

    def test_concurrent_execution_uses_one_adapter_per_worker(self):
        created: list[FakeAdapter] = []

        def factory() -> FakeAdapter:
            adapter = FakeAdapter(latency_ms=1.0)
            created.append(adapter)
            return adapter

        metrics = benchmark_query(
            FakeAdapter(),
            make_query(),
            options=ExecutorOptions(iterations=6, warmup=0, concurrency=3, capture_plan=False),
            adapter_factory=factory,
        )
        assert metrics.error is None
        assert len(created) == 3
        assert all(a.connected and a.closed for a in created)
        assert metrics.stats.count == 6  # 3 workers × (6 // 3) iterations
        assert len(metrics.latencies_ms) == 6

    def test_summarize_latencies(self):
        assert summarize_latencies([]) == {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0}
        summary = summarize_latencies([10.0, 20.0, 30.0])
        assert summary["count"] == 3
        assert summary["mean"] == pytest.approx(20.0)
        assert summary["median"] == 20.0
        assert summary["min"] == 10.0 and summary["max"] == 30.0


class TestExpandQueries:
    def test_single_param_combination_keeps_query_id(self):
        query = make_query()
        entries = expand_queries([query])
        assert len(entries) == 1
        assert entries[0].query_id == "q"
        assert entries[0].query_name == "q"
        assert entries[0].params == {}

    def test_multiple_param_combinations_get_numbered_ids(self):
        query = parse_query_text(
            "-- name: order_history\n"
            "-- params: customer_id=1,50\n"
            "SELECT id FROM orders WHERE customer_id = :customer_id;"
        )[0]
        entries = expand_queries([query])
        assert [(e.query_id, e.query_name, e.params) for e in entries] == [
            ("order_history#1", "order_history #1", {"customer_id": 1}),
            ("order_history#2", "order_history #2", {"customer_id": 50}),
        ]
        assert all(isinstance(e, QueryEntry) for e in entries)

    def test_sweep_false_measures_only_the_first_parameter_set(self):
        query = parse_query_text(
            "-- name: order_history\n"
            "-- params: customer_id=1,50,250\n"
            "SELECT id FROM orders WHERE customer_id = :customer_id;"
        )[0]
        entries = expand_queries([query], sweep=False)
        assert len(entries) == 1
        assert entries[0].query_id == "order_history"
        assert entries[0].params == {"customer_id": 1}


class TestOrchestratorOnAdapter:
    def test_run_benchmark_on_adapter_builds_run(self):
        adapter = FakeAdapter()
        config = Config(project="proj", benchmarks={"iterations": 2, "warmup": 0})
        config.project_root = "."
        queries = parse_query_text(
            "-- name: one\nSELECT id FROM orders WHERE customer_id = :customer_id;\n"
            "-- name: two\nSELECT id FROM products WHERE id = 1;"
        )

        run = run_benchmark_on_adapter(adapter, expand_queries(queries), config, environment="ci")

        assert run.environment == "ci"
        assert run.kind == "benchmark"
        assert run.concurrency == 1
        assert run.config_hash == config.config_hash()
        assert [q.query_id for q in run.queries] == ["one", "two"]
        assert all(q.error is None for q in run.queries)
        assert all(q.stats.count == 2 for q in run.queries)
        assert run.metadata["database_context"]["existing_indexes"] == []
        assert run.metadata["database_context"]["relation_stats"]["orders"]["estimated_rows"] == 1000
        assert run.duration_ms >= 0

    def test_query_exception_does_not_abort_run(self, monkeypatch):
        adapter = FakeAdapter()

        calls = {"n": 0}
        real = benchmark_query

        def flaky(adapter_, query, params=None, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("unexpected driver failure")
            return real(adapter_, query, params, **kwargs)

        monkeypatch.setattr("traceimpact.benchmark.orchestrator.benchmark_query", flaky)
        config = Config(benchmarks={"iterations": 1, "warmup": 0})
        queries = parse_query_text("-- name: a\nSELECT 1;\n-- name: b\nSELECT 2;")

        run = run_benchmark_on_adapter(adapter, expand_queries(queries), config)

        assert [q.error for q in run.queries] == ["unexpected driver failure", None]
        assert run.queries[0].stats.count == 0


class TestSeeding:
    def _config(self, tmp_path, **benchmarks):
        (tmp_path / "migrations").mkdir(exist_ok=True)
        (tmp_path / "migrations" / "001_schema.sql").write_text("CREATE TABLE t (id int);", encoding="utf-8")
        (tmp_path / "migrations" / "002_data.sql").write_text("INSERT INTO t VALUES (1);", encoding="utf-8")
        (tmp_path / "migrations" / "003_extra.sql").write_text("ALTER TABLE t ADD COLUMN x int;", encoding="utf-8")
        (tmp_path / "seed.sql").write_text("INSERT INTO t VALUES (2);", encoding="utf-8")
        config = Config(benchmarks={"migrations_dir": "migrations", **benchmarks})
        config.project_root = str(tmp_path)
        return config

    def test_migration_files_sorted_and_filtered(self, tmp_path):
        config = self._config(tmp_path)
        assert [p.name for p in migration_files(config)] == ["001_schema.sql", "002_data.sql", "003_extra.sql"]

        config = self._config(tmp_path, migrations_exclude=["003_*.sql"])
        assert [p.name for p in migration_files(config)] == ["001_schema.sql", "002_data.sql"]

        config = self._config(tmp_path, migrations_include=["00[12]_*.sql"])
        assert [p.name for p in migration_files(config)] == ["001_schema.sql", "002_data.sql"]

    def test_migration_files_without_dir_returns_empty(self):
        assert migration_files(Config()) == []

    def test_migration_files_missing_dir_raises(self, tmp_path):
        config = Config(benchmarks={"migrations_dir": "missing"})
        config.project_root = str(tmp_path)
        with pytest.raises(BenchmarkError, match="Migrations directory not found"):
            migration_files(config)

    def test_apply_migrations_executes_in_order(self, tmp_path):
        config = self._config(tmp_path)
        adapter = FakeAdapter()
        log: list[str] = []
        files = apply_migrations(adapter, config, log=log)
        assert len(files) == 3
        assert adapter.scripts == [
            "CREATE TABLE t (id int);",
            "INSERT INTO t VALUES (1);",
            "ALTER TABLE t ADD COLUMN x int;",
        ]
        assert log == ["applied migration 001_schema.sql", "applied migration 002_data.sql", "applied migration 003_extra.sql"]

    def test_apply_seed_sql(self, tmp_path):
        config = self._config(tmp_path, seed_sql="seed.sql")
        adapter = FakeAdapter()
        log: list[str] = []
        assert apply_seed(adapter, config, log=log) is True
        assert adapter.scripts == ["INSERT INTO t VALUES (2);"]
        assert log == ["ran seed SQL seed.sql"]

    def test_apply_seed_sql_missing_raises(self, tmp_path):
        config = self._config(tmp_path, seed_sql="nope.sql")
        with pytest.raises(BenchmarkError, match="Seed SQL file not found"):
            apply_seed(FakeAdapter(), config)

    def test_apply_seed_script_passes_dataset_env(self, tmp_path):
        script = tmp_path / "seed.py"
        script.write_text(
            "import os, sys\n"
            "assert os.environ['TRACEIMPACT_DATABASE_URL'] == 'postgresql://fake/db'\n"
            "assert os.environ['TRACEIMPACT_DATASET_SIZE'] == '1234'\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        config = self._config(tmp_path, seed_script="seed.py", dataset_sizes=[1234])
        adapter = FakeAdapter()
        log: list[str] = []
        assert apply_seed(adapter, config, dataset_size=1234, log=log) is True
        assert log == ["ran seed script seed.py (dataset_size=1234)"]

    def test_apply_seed_script_failure_raises_with_output(self, tmp_path):
        script = tmp_path / "seed.py"
        script.write_text("import sys\nprint('boom-detail')\nsys.exit(3)\n", encoding="utf-8")
        config = self._config(tmp_path, seed_script="seed.py")
        with pytest.raises(BenchmarkError, match="Seed script failed"):
            apply_seed(FakeAdapter(), config)

    def test_apply_seed_returns_false_when_not_configured(self, tmp_path):
        config = self._config(tmp_path)
        assert apply_seed(FakeAdapter(), config) is False


class _FakeIsolation:
    """Isolation provider double that yields a fixed DSN."""

    def __init__(self, dsn: str = "postgresql://fake/isolated") -> None:
        self.dsn = dsn
        self.entered = False
        self.exited = False

    @contextmanager
    def session(self):
        self.entered = True
        try:
            yield IsolationInfo(mode="scratch", dsn=self.dsn, database="isolated")
        finally:
            self.exited = True


class TestRunBenchmarkSafety:
    def _setup(self, tmp_path, **benchmarks):
        (tmp_path / "migrations").mkdir()
        (tmp_path / "migrations" / "001.sql").write_text("CREATE TABLE t (id int);", encoding="utf-8")
        (tmp_path / "seed.sql").write_text("INSERT INTO t VALUES (1);", encoding="utf-8")
        config = Config(
            benchmarks={
                "iterations": 1,
                "warmup": 0,
                "migrations_dir": "migrations",
                "seed_sql": "seed.sql",
                "dataset_sizes": [],
                **benchmarks,
            }
        )
        config.project_root = str(tmp_path)
        return config

    def test_non_isolated_target_is_never_migrated_or_seeded_by_default(self, tmp_path, monkeypatch):
        config = self._setup(tmp_path)
        adapter = FakeAdapter()
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        runs = run_benchmark(config, [make_query()], dsn_override="postgresql://fake/target", use_isolation=False)

        assert len(runs) == 1
        assert adapter.scripts == []  # no migrations, no seed, no schema reset
        assert runs[0].metadata["isolation"] == "none"
        assert adapter.connected and adapter.closed

    def test_setup_target_true_allows_migrations_and_seeding_on_target(self, tmp_path, monkeypatch):
        config = self._setup(tmp_path, setup_target=True)
        adapter = FakeAdapter()
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        run_benchmark(config, [make_query()], dsn_override="postgresql://fake/target", use_isolation=False)

        assert adapter.scripts == ["CREATE TABLE t (id int);", "INSERT INTO t VALUES (1);"]

    def test_explicit_setup_target_argument_overrides_config(self, tmp_path, monkeypatch):
        config = self._setup(tmp_path)  # setup_target False in config
        adapter = FakeAdapter()
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        run_benchmark(
            config,
            [make_query()],
            dsn_override="postgresql://fake/target",
            use_isolation=False,
            setup_target=True,
        )
        assert len(adapter.scripts) == 2

    def test_isolated_run_applies_migrations_and_seed_inside_isolation(self, tmp_path, monkeypatch):
        config = self._setup(tmp_path, dataset_sizes=[1000])
        adapter = FakeAdapter(dsn="postgresql://fake/isolated")
        isolation = _FakeIsolation()
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_isolation", lambda cfg, dsn: isolation)
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        runs = run_benchmark(config, [make_query()], dsn_override="postgresql://fake/target", use_isolation=True)

        assert isolation.entered and isolation.exited
        assert adapter.scripts == ["CREATE TABLE t (id int);", "INSERT INTO t VALUES (1);"]
        assert runs[0].metadata["isolation"] == "scratch"
        assert runs[0].dataset_size == 1000

    def test_multiple_dataset_sizes_reset_schema_between_runs(self, tmp_path, monkeypatch):
        config = self._setup(tmp_path, dataset_sizes=[100, 200])
        adapter = FakeAdapter()
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_isolation", lambda cfg, dsn: _FakeIsolation())
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        runs = run_benchmark(config, [make_query()], dsn_override="postgresql://fake/target", use_isolation=True)

        assert [r.dataset_size for r in runs] == [100, 200]
        assert adapter.scripts == [
            "CREATE TABLE t (id int);",
            "INSERT INTO t VALUES (1);",
            # second run: reset then re-apply migration + seed
            "DROP SCHEMA public CASCADE; CREATE SCHEMA public;",
            "CREATE TABLE t (id int);",
            "INSERT INTO t VALUES (1);",
        ]

    @pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
    def test_isolated_run_closes_adapter_and_exits_isolation_when_setup_fails(
        self, tmp_path, monkeypatch, error_type
    ):
        config = self._setup(tmp_path, dataset_sizes=[1000])
        adapter = FakeAdapter(dsn="postgresql://fake/isolated")
        isolation = _FakeIsolation()

        def fail_script(sql_text):
            adapter.scripts.append(sql_text)
            raise error_type("migration interrupted")

        adapter.execute_script = fail_script  # type: ignore[method-assign]
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_isolation", lambda cfg, dsn: isolation)
        monkeypatch.setattr("traceimpact.benchmark.orchestrator.create_adapter", lambda dsn, **kw: adapter)

        with pytest.raises(error_type, match="migration interrupted"):
            run_benchmark(config, [make_query()], dsn_override="postgresql://fake/target", use_isolation=True)

        assert adapter.connected and adapter.closed
        assert isolation.entered and isolation.exited
        assert adapter.scripts == ["CREATE TABLE t (id int);"]

    def test_missing_database_url_raises_configuration_error(self, monkeypatch):
        monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with pytest.raises(Exception, match="No database URL configured"):
            run_benchmark(Config(), [make_query()])

    def test_no_queries_raises_benchmark_error(self, tmp_path):
        config = self._setup(tmp_path)
        with pytest.raises(BenchmarkError, match="No queries to benchmark"):
            run_benchmark(config, [], dsn_override="postgresql://fake/target", use_isolation=False)


class TestWriteCost:
    def test_estimate_storage_mb(self):
        assert estimate_storage_mb(1024, 0, 1) is None
        btree = estimate_storage_mb(1024 * 1024, 10000, 2)
        assert btree == pytest.approx(round(10000 * (16 + 16) * 1.3 / (1024 * 1024), 3))
        gin = estimate_storage_mb(1024 * 1024, 10000, 1, "gin")
        assert gin > estimate_storage_mb(1024 * 1024, 10000, 1, "btree")
        assert estimate_storage_mb(1024 * 1024, 10000, 5, "hash") == estimate_storage_mb(1024 * 1024, 10000, 1, "hash")

    def test_apply_heuristic_write_cost(self):
        rec = IndexRecommendation(
            table="orders",
            columns=["customer_id", "created_at"],
            method="btree",
            reason="test",
            sql="CREATE INDEX idx ON orders (customer_id, created_at);",
        )
        apply_heuristic_write_cost(rec, table_size_bytes=8 * 1024 * 1024, row_count=50000, existing_index_count=3)
        assert rec.storage_estimate_mb is not None and rec.storage_estimate_mb > 0
        assert rec.write_overhead_pct == 25.0  # 100 / (3 + 1)
        assert any("heuristic" in t for t in rec.tradeoffs)

        single = IndexRecommendation(table="t", columns=["a"], method="btree", reason="r", sql="s")
        apply_heuristic_write_cost(single, table_size_bytes=0, row_count=0, existing_index_count=0)
        assert single.storage_estimate_mb is None
        assert single.write_overhead_pct == 100.0

    def test_replayable_entries_filters_parameters_ddl_and_session_statements(self):
        from traceimpact.benchmark.workload import WorkloadEntry, replayable_entries

        entries = [
            WorkloadEntry(query="SELECT count(*) FROM orders WHERE customer_id = $1"),
            WorkloadEntry(query="CREATE TABLE t (id int)"),
            WorkloadEntry(query="ALTER TABLE t ADD COLUMN x int"),
            WorkloadEntry(query="DROP TABLE t"),
            WorkloadEntry(query="  set statement_timeout = 1000"),
            WorkloadEntry(query="BEGIN"),
            WorkloadEntry(query="ANALYZE orders"),
            WorkloadEntry(query="VACUUM orders"),
            WorkloadEntry(query="SELECT count(*) FROM customers"),
            WorkloadEntry(query="   "),
        ]
        kept = replayable_entries(entries)
        assert [e.query for e in kept] == ["SELECT count(*) FROM customers"]

    def test_summarise_write_cost(self):
        overhead, notes = summarise_write_cost(0.0, 1.0)
        assert overhead is None and notes == []

        overhead, notes = summarise_write_cost(10.0, 11.0)
        assert overhead == 10.0
        assert "changed from 10.00 ms to 11.00 ms (+10.0%)" in notes[0]
        assert len(notes) == 1

        overhead, notes = summarise_write_cost(10.0, 20.0)
        assert overhead == 100.0
        assert any("Write overhead is high" in n for n in notes)
