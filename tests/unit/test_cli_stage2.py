"""Tests for Stage 2 CLI commands: check (PR/local workflow) and command help."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from traceimpact.analysis.statistics import latency_stats
from traceimpact.ci.context import PrContext
from traceimpact.cli.commands import check as check_module
from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.impact import select_changed_queries as real_select_changed_queries
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.models.query import Query
from traceimpact.storage.ids import baseline_from_metrics
from traceimpact.storage.sqlite_store import SQLiteStore

MIGRATION_001 = (
    "CREATE TABLE orders (id integer PRIMARY KEY, customer_id integer, status text, created_at timestamptz);\n"
    "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);\n"
)
MIGRATION_002 = (
    "DROP INDEX idx_orders_status_created_at;\n"
    "CREATE INDEX idx_orders_status ON orders (status);\n"
)
QUERIES = """\
-- name: order_history
SELECT id FROM orders WHERE customer_id = 1 ORDER BY created_at DESC LIMIT 20;

-- name: orders_by_status
SELECT id FROM orders WHERE status = 'paid' ORDER BY created_at DESC LIMIT 50;

-- name: product_search
SELECT 1 AS one;
"""


def _metric(query: Query, latency: float, reads: int = 10) -> QueryMetrics:
    latencies = [latency, latency + 0.01, latency - 0.01, latency + 0.02, latency - 0.02, latency]
    return QueryMetrics(
        query_id=query.id,
        query_fingerprint=query.fingerprint,
        query_name=query.name,
        sql=query.sql,
        normalized_sql=query.normalized_sql,
        stats=latency_stats(latencies),
        latencies_ms=latencies,
        buffers=BufferStats(shared_read=reads, shared_hit=50),
        execution_time_ms=latency,
        iterations=len(latencies),
    )


def _queries(root: Path) -> list[Query]:
    from traceimpact.sql.query_files import load_query_file

    return load_query_file(root / "queries.sql")


def _make_project(tmp_path: Path, *, extra_ci: str = "") -> Path:
    root = tmp_path / "proj"
    (root / "migrations").mkdir(parents=True)
    (root / "migrations" / "001_initial.sql").write_text(MIGRATION_001, encoding="utf-8")
    (root / "migrations" / "002_regression.sql").write_text(MIGRATION_002, encoding="utf-8")
    (root / "queries.sql").write_text(QUERIES, encoding="utf-8")
    config_path = root / "traceimpact.yml"
    config_path.write_text(
        "project: check-test\n"
        "database:\n"
        "  url: postgresql://postgres@localhost:5432/check_db\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  iterations: 6\n"
        "  warmup: 0\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        "  mode: scratch\n"
        "ci:\n"
        "  baseline: main\n"
        "  changed_queries_only: true\n"
        "  report: reports/check.html\n"
        "  json_report: reports/check.json\n"
        "  markdown_report: reports/check.md\n"
        + extra_ci,
        encoding="utf-8",
    )
    return root


def _seed_baselines(root: Path, queries: list[Query], latency: float = 1.0) -> None:
    config = load_config(str(root / "traceimpact.yml"))
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        metrics = [_metric(q, latency) for q in queries]
        run = BenchmarkRun(
            id="base-run",
            kind="benchmark",
            environment=config.project,
            git_branch="main",
            git_commit="base123",
            queries=metrics,
        )
        for item in metrics:
            store.save_baseline(baseline_from_metrics(item, run), label="main")
    finally:
        store.close()


def _patch_run(monkeypatch, *, latency: float = 1.0, reads: int = 10, per_query: dict | None = None):
    captured = {"queries": [], "calls": []}

    def fake_run_benchmark(config, queries, **kwargs):
        captured["queries"].append([q.id for q in queries])
        captured["calls"].append(kwargs)
        metrics = []
        for q in queries:
            q_latency, q_reads = latency, reads
            if per_query and q.id in per_query:
                q_latency, q_reads = per_query[q.id]
            metrics.append(_metric(q, q_latency, q_reads))
        run = BenchmarkRun(
            id="check-run",
            kind=kwargs.get("kind", "check"),
            environment=config.project,
            git_branch="feature",
            git_commit="head456",
            queries=metrics,
        )
        return [run]

    monkeypatch.setattr(check_module, "run_benchmark", fake_run_benchmark)
    return captured


def _patch_selection(monkeypatch, changed_files: list[str]):
    def wrapper(config, queries, **kwargs):
        return real_select_changed_queries(
            config,
            queries,
            changed_files=changed_files,
            include_code=False,
            store=kwargs.get("store"),
        )

    monkeypatch.setattr(check_module, "select_changed_queries", wrapper)


class _FakeProvider:
    def __init__(self):
        self.checks = []
        self.comments = []

    def publish_check(self, **kwargs):
        self.checks.append(kwargs)
        return type(
            "PublishResult",
            (),
            {
                "ok": True,
                "skipped": False,
                "kind": "check",
                "id": "check-1",
                "url": "https://example.test/check/1",
                "detail": "created",
                "to_dict": lambda self: {"kind": "check", "ok": True, "id": "check-1"},
            },
        )()

    def publish_comment(self, **kwargs):
        self.comments.append(kwargs)
        return type(
            "PublishResult",
            (),
            {
                "ok": True,
                "skipped": False,
                "kind": "comment",
                "id": "comment-1",
                "url": "https://example.test/comment/1",
                "detail": "created",
                "to_dict": lambda self: {"kind": "comment", "ok": True, "id": "comment-1"},
            },
        )()


def test_help_for_stage2_commands():
    runner = CliRunner()
    for args in (["scan", "--help"], ["check", "--help"], ["impact", "--help"], ["impact", "analyze", "--help"], ["verify", "--help"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, (args, result.output)
    impact_help = runner.invoke(cli, ["impact", "--help"])
    for sub in ("analyze", "list", "show", "candidates", "delete"):
        assert sub in impact_help.output


def test_check_selects_changed_queries_and_filters_baselines(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    captured = _patch_run(monkeypatch, latency=1.0)
    _patch_selection(monkeypatch, ["migrations/002_regression.sql"])
    local = PrContext(provider="local")
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: local)
    monkeypatch.chdir(root)
    out_file = tmp_path / "check.json"
    runner = CliRunner()

    result = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["fail_on"] == "warning"
    assert payload["context"]["provider"] == "local"
    assert payload["selection"]["mode"] == "changed"
    assert payload["selection"]["migration_files"] == ["migrations/002_regression.sql"]
    assert set(payload["selection"]["affected_query_ids"]) == {"order_history", "orders_by_status"}
    assert payload["impact_id"]
    # Local mode never publishes remotely; the skipped result is reported.
    assert len(payload["published"]) == 1
    assert payload["published"][0]["kind"] == "check"
    assert payload["published"][0]["id"] is None
    assert "local mode" in payload["published"][0]["detail"]

    # Only affected queries were benchmarked.
    assert captured["queries"] == [["order_history", "orders_by_status"]]
    assert captured["calls"][0]["kind"] == "check"
    comparison = payload["pairs"][0]["comparison"]
    assert comparison["verdict"] == "pass"
    assert comparison["counts"].get("missing", 0) == 0
    assert {f["query_id"] for f in comparison["findings"]} == {"order_history", "orders_by_status"}

    # Reports and impact record were persisted.
    assert len(payload["reports"]) == 3
    for path in payload["reports"]:
        assert Path(path).is_file()
    assert (root / "reports" / "check.html").is_file()
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        impact = store.get_impact(payload["impact_id"])
        assert impact is not None
        assert set(impact.affected_query_ids()) == {"order_history", "orders_by_status"}
        assert impact.fix_candidates
        runs = store.list_runs(limit=10)
        assert runs and runs[0]["id"] == "check-run"
    finally:
        store.close()
    assert "Changed-query selection" in payload["summary"]
    assert "Gate passed" in payload["summary"]


def test_check_regression_exits_10_and_fail_on_none_passes(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    _patch_run(monkeypatch, per_query={"order_history": (8.0, 400), "orders_by_status": (8.0, 400)})
    _patch_selection(monkeypatch, ["migrations/002_regression.sql"])
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    runner = CliRunner()

    out_file = tmp_path / "check-fail.json"
    result = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--no-publish",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 10, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["ok"] is False
    comparison = payload["pairs"][0]["comparison"]
    assert comparison["verdict"] == "fail"
    findings = {f["query_id"]: f for f in comparison["findings"]}
    assert findings["order_history"]["severity"] == "critical"
    assert findings["order_history"]["diagnosis"]["root_cause"] in {
        "scan_strategy_change",
        "buffer_increase",
        "index_change",
        "unknown",
        "plan_change",
    }
    assert "Gate failed" in payload["summary"]

    # A relaxed fail-on policy keeps the same measurements but exits 0.
    relaxed_file = tmp_path / "check-relaxed.json"
    relaxed = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--fail-on",
            "none",
            "--no-publish",
            "-o",
            str(relaxed_file),
        ],
    )
    assert relaxed.exit_code == 0, relaxed.output
    relaxed_payload = json.loads(relaxed_file.read_text(encoding="utf-8"))
    assert relaxed_payload["ok"] is True
    assert relaxed_payload["fail_on"] == "none"
    assert relaxed_payload["pairs"][0]["comparison"]["verdict"] == "fail"


def test_check_no_affected_queries_skips_benchmarking(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    captured = _patch_run(monkeypatch)
    _patch_selection(monkeypatch, ["README.md"])
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    out_file = tmp_path / "check-none.json"
    runner = CliRunner()

    result = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--no-publish",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["ok"] is True
    assert payload["selection"]["mode"] == "none"
    assert payload["pairs"] == []
    assert payload["reports"] == []
    assert captured["queries"] == []
    assert any("No queries selected" in note for note in payload["selection"]["notes"])
    assert "No queries were benchmarked" in payload["summary"]
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        assert store.list_runs(limit=10) == []
        # The impact record for the changed file was still persisted for traceability.
        impacts = store.list_impacts()
        assert impacts
    finally:
        store.close()


def test_check_all_queries_and_no_impact_bypass_selection(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    captured = _patch_run(monkeypatch)

    def fail_selection(*args, **kwargs):  # pragma: no cover - must not be called
        raise AssertionError("changed-query selection should be bypassed")

    monkeypatch.setattr(check_module, "select_changed_queries", fail_selection)
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    runner = CliRunner()

    all_file = tmp_path / "check-all.json"
    all_result = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--all-queries",
            "--no-publish",
            "-o",
            str(all_file),
        ],
    )
    assert all_result.exit_code == 0, all_result.output
    all_payload = json.loads(all_file.read_text(encoding="utf-8"))
    assert all_payload["selection"]["mode"] == "all"
    assert captured["queries"][-1] == ["order_history", "orders_by_status", "product_search"]
    assert any("--all-queries" in note for note in all_payload["selection"]["notes"])

    no_impact_file = tmp_path / "check-no-impact.json"
    no_impact = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--no-impact",
            "--no-publish",
            "-o",
            str(no_impact_file),
        ],
    )
    assert no_impact.exit_code == 0, no_impact.output
    no_impact_payload = json.loads(no_impact_file.read_text(encoding="utf-8"))
    assert no_impact_payload["selection"]["mode"] == "all"
    assert no_impact_payload["impact_id"] is None
    assert any("Impact analysis disabled" in note for note in no_impact_payload["selection"]["notes"])


def test_check_all_queries_unrelated_changes_do_not_persist_empty_impact(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    _patch_run(monkeypatch)
    monkeypatch.setattr(check_module, "detect_changed_files", lambda config, base_ref=None: ["README.md"])
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    out_file = tmp_path / "check-all-empty.json"

    result = CliRunner().invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--all-queries",
            "--no-publish",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["selection"]["mode"] == "all"
    assert payload["impact_id"]
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        assert store.list_impacts() == []
    finally:
        store.close()


def test_check_publishes_check_run_and_pr_comment_when_enabled(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    queries = _queries(root)
    _seed_baselines(root, queries)
    _patch_run(monkeypatch, latency=1.0)
    _patch_selection(monkeypatch, ["migrations/002_regression.sql"])
    context = PrContext(
        provider="github",
        repository="acme/shop",
        pr_number=12,
        is_pull_request=True,
        token="tok",
        head_sha="head456",
        base_ref="main",
    )
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: context)
    provider = _FakeProvider()
    monkeypatch.setattr(check_module, "get_provider", lambda ctx, config: provider)
    monkeypatch.chdir(root)
    out_file = tmp_path / "check-pr.json"
    runner = CliRunner()

    result = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert [p["kind"] for p in payload["published"]] == ["check", "comment"]
    assert len(provider.checks) == 1
    check_call = provider.checks[0]
    assert check_call["name"] == "TraceImpact"
    assert check_call["head_sha"] == "head456"
    assert check_call["conclusion"] == "success"
    assert check_call["external_id"] == payload["impact_id"]
    assert "Changed-query selection" in check_call["summary"]
    assert len(provider.comments) == 1
    comment_call = provider.comments[0]
    assert comment_call["pr_number"] == 12
    assert "<!-- traceimpact:summary -->" in comment_call["marker"]

    # Publishing can be disabled per run and via config.
    provider.checks.clear()
    provider.comments.clear()
    monkeypatch.setattr(check_module, "get_provider", lambda ctx, config: (_ for _ in ()).throw(AssertionError("no provider")))
    disabled = runner.invoke(
        cli,
        [
            "check",
            "--config",
            str(root / "traceimpact.yml"),
            "--format",
            "json",
            "--no-publish",
            "-o",
            str(tmp_path / "check-nopub.json"),
        ],
    )
    assert disabled.exit_code == 0, disabled.output
    assert json.loads((tmp_path / "check-nopub.json").read_text(encoding="utf-8"))["published"] == []


def test_check_missing_baselines_returns_storage_error(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    _patch_run(monkeypatch)
    _patch_selection(monkeypatch, ["migrations/002_regression.sql"])
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["check", "--config", str(root / "traceimpact.yml"), "--no-publish", "--no-html", "--no-markdown", "--no-json"],
    )
    assert result.exit_code == 8, result.output


def test_check_changed_queries_only_false_benchmarks_all(tmp_path, monkeypatch):
    root = _make_project(tmp_path, extra_ci="")
    # Rewrite config with changed_queries_only: false.
    config_path = root / "traceimpact.yml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace("changed_queries_only: true", "changed_queries_only: false"),
        encoding="utf-8",
    )
    queries = _queries(root)
    _seed_baselines(root, queries)
    captured = _patch_run(monkeypatch)

    def fail_selection(*args, **kwargs):  # pragma: no cover
        raise AssertionError("selection should not be used when disabled")

    monkeypatch.setattr(check_module, "select_changed_queries", fail_selection)
    monkeypatch.setattr(check_module, "detect_pr_context", lambda config: PrContext(provider="local"))
    monkeypatch.chdir(root)
    out_file = tmp_path / "check-all-disabled.json"
    result = CliRunner().invoke(
        cli,
        [
            "check",
            "--config",
            str(config_path),
            "--format",
            "json",
            "--no-publish",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["selection"]["mode"] == "all"
    assert any("changed_queries_only is false" in note for note in payload["selection"]["notes"])
    assert captured["queries"] == [["order_history", "orders_by_status", "product_search"]]
