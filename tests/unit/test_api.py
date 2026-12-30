"""Tests for the optional FastAPI application (read endpoints and error handling)."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from traceimpact.analysis.statistics import latency_stats  # noqa: E402
from traceimpact.api.app import create_app  # noqa: E402
from traceimpact.models.benchmark import BenchmarkRun, QueryMetrics  # noqa: E402
from traceimpact.models.regression import ComparisonReport  # noqa: E402
from traceimpact.storage.ids import baseline_from_metrics  # noqa: E402
from traceimpact.storage.sqlite_store import SQLiteStore  # noqa: E402


def _metrics(query_id: str, latencies: list[float]) -> QueryMetrics:
    return QueryMetrics(
        query_id=query_id,
        query_name=query_id,
        query_fingerprint=f"fp-{query_id}",
        sql="SELECT 1",
        stats=latency_stats(latencies),
        latencies_ms=list(latencies),
        execution_time_ms=1.0,
    )


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: api-test\n"
        "database:\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n",
        encoding="utf-8",
    )
    store = SQLiteStore(tmp_path / ".traceimpact" / "traceimpact.db")
    run = BenchmarkRun(
        id="run-1",
        kind="benchmark",
        environment="ci",
        git_branch="main",
        git_commit="abc1234",
        queries=[_metrics("q1", [1.0, 1.1, 1.2, 1.0, 1.05])],
    )
    store.save_run(run)
    baseline = baseline_from_metrics(run.queries[0], run)
    store.save_baseline(baseline, label="main")
    comparison = ComparisonReport(
        id="cmp-1",
        created_at="2026-01-01T00:00:00+00:00",
        baseline_label="main",
        environment="ci",
        verdict="pass",
        summary="No regressions detected. Verdict: PASS.",
        counts={"total": 1, "unchanged": 1},
    )
    store.save_comparison(comparison)
    store.save_report(kind="report", format="html", path="reports/report.html")
    store.close()
    return {"config_path": config_path, "baseline": baseline, "tmp_path": tmp_path}


@pytest.fixture
def client(project):
    app = create_app(str(project["config_path"]))
    return TestClient(app)


def test_health(client):
    from traceimpact.version import __version__

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "project": "api-test", "version": __version__}


def test_list_and_get_baseline(client, project):
    baseline = project["baseline"]

    listed = client.get("/api/v1/baselines")
    assert listed.status_code == 200
    items = listed.json()["baselines"]
    assert len(items) == 1
    assert items[0]["id"] == baseline.id
    assert items[0]["label"] == "main"

    filtered = client.get("/api/v1/baselines", params={"label": "main", "fingerprint": "fp-q1"})
    assert len(filtered.json()["baselines"]) == 1
    assert client.get("/api/v1/baselines", params={"label": "other"}).json()["baselines"] == []

    detail = client.get(f"/api/v1/baselines/{baseline.id}")
    assert detail.status_code == 200
    assert detail.json()["query_id"] == "q1"
    assert detail.json()["stats"]["count"] == 5


def test_baseline_404_and_delete(client, project):
    assert client.get("/api/v1/baselines/missing").status_code == 404
    assert client.delete("/api/v1/baselines/missing").status_code == 404

    baseline_id = project["baseline"].id
    deleted = client.delete(f"/api/v1/baselines/{baseline_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": baseline_id}
    assert client.get(f"/api/v1/baselines/{baseline_id}").status_code == 404


def test_runs_comparisons_reports_endpoints(client):
    runs = client.get("/api/v1/runs").json()["runs"]
    assert [r["id"] for r in runs] == ["run-1"]
    run = client.get("/api/v1/runs/run-1")
    assert run.status_code == 200
    assert run.json()["queries"][0]["query_id"] == "q1"
    assert client.get("/api/v1/runs/nope").status_code == 404

    comparisons = client.get("/api/v1/comparisons").json()["comparisons"]
    assert [c["id"] for c in comparisons] == ["cmp-1"]
    comparison = client.get("/api/v1/comparisons/cmp-1")
    assert comparison.status_code == 200
    assert comparison.json()["verdict"] == "pass"
    assert client.get("/api/v1/comparisons/nope").status_code == 404

    reports = client.get("/api/v1/reports").json()["reports"]
    assert len(reports) == 1
    assert reports[0]["path"] == "reports/report.html"


def test_latest_report_formats(client):
    html = client.get("/api/v1/report/latest")
    assert html.status_code == 200
    assert html.headers["content-type"].startswith("text/html")
    assert "TraceImpact Report" in html.text
    assert "api-test" in html.text

    markdown = client.get("/api/v1/report/latest", params={"format": "markdown"})
    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/plain")
    assert markdown.text.startswith("# TraceImpact Report")

    as_json = client.get("/api/v1/report/latest", params={"format": "json"})
    assert as_json.status_code == 200
    payload = as_json.json()
    assert payload["run"]["id"] == "run-1"
    assert payload["comparison"]["verdict"] == "pass"

    invalid = client.get("/api/v1/report/latest", params={"format": "pdf"})
    assert invalid.status_code == 422


def test_latest_report_without_runs_returns_404(project, tmp_path):
    config_path = tmp_path / "empty.yml"
    config_path.write_text("project: empty\nmetadata:\n  path: .traceimpact/empty.db\n", encoding="utf-8")
    client = TestClient(create_app(str(config_path)))
    response = client.get("/api/v1/report/latest")
    assert response.status_code == 404


def test_explain_without_database_url_returns_400(client):
    response = client.post("/api/v1/explain", json={"sql": "SELECT 1"})
    assert response.status_code == 400
    assert "No database URL configured" in response.json()["detail"]


def test_validation_errors_return_422(client):
    assert client.post("/api/v1/explain", json={}).status_code == 422
    assert client.get("/api/v1/baselines", params={"limit": 0}).status_code == 422


def _impact_project(tmp_path):
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_initial.sql").write_text(
        "CREATE TABLE orders (id integer PRIMARY KEY, status text, created_at timestamptz);\n"
        "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at DESC);\n",
        encoding="utf-8",
    )
    (tmp_path / "migrations" / "002_regression.sql").write_text(
        "DROP INDEX idx_orders_status_created_at;\n"
        "CREATE INDEX idx_orders_status ON orders (status);\n",
        encoding="utf-8",
    )
    (tmp_path / "queries.sql").write_text(
        "-- name: orders_by_status\n"
        "SELECT id FROM orders WHERE status = 'paid' ORDER BY created_at DESC LIMIT 10;\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: api-impact\n"
        "database:\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  dataset_sizes: []\n",
        encoding="utf-8",
    )
    return config_path


def test_impact_and_verification_endpoints(tmp_path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config_path = _impact_project(tmp_path)
    client = TestClient(create_app(str(config_path)))

    empty = client.get("/api/v1/impacts")
    assert empty.status_code == 200
    assert empty.json() == {"impacts": [], "stats": {"impacts": 0, "fix_candidates": 0, "verifications": 0}}
    assert client.get("/api/v1/impacts/latest").status_code == 404
    assert client.get("/api/v1/impacts/missing").status_code == 404
    assert client.get("/api/v1/impacts/missing/candidates").status_code == 404
    assert client.delete("/api/v1/impacts/missing").status_code == 404
    assert client.get("/api/v1/verifications/missing").status_code == 404
    assert client.get("/api/v1/verifications").json() == {"verifications": []}

    analyzed = client.post(
        "/api/v1/impact/analyze",
        json={"migration_files": ["migrations/002_regression.sql"], "include_code": False},
    )
    assert analyzed.status_code == 200, analyzed.text
    record = analyzed.json()
    impact_id = record["id"]
    assert record["project"] == "api-impact"
    assert {c["operation"] for c in record["changes"]} == {"index_dropped", "index_added"}
    assert [q["query_id"] for q in record["affected_queries"]] == ["orders_by_status"]
    assert record["fix_candidates"]
    candidate_id = record["fix_candidates"][0]["id"]

    listed = client.get("/api/v1/impacts")
    assert listed.status_code == 200
    payload = listed.json()
    assert [row["id"] for row in payload["impacts"]] == [impact_id]
    assert payload["stats"]["impacts"] == 1
    assert payload["stats"]["fix_candidates"] == len(record["fix_candidates"])
    assert client.get("/api/v1/impacts", params={"schema_version": record["schema_version"]}).json()["impacts"]
    assert client.get("/api/v1/impacts", params={"project": "other"}).json()["impacts"] == []
    assert client.get("/api/v1/impacts", params={"limit": 0}).status_code == 422

    latest = client.get("/api/v1/impacts/latest")
    assert latest.status_code == 200 and latest.json()["id"] == impact_id
    detail = client.get(f"/api/v1/impacts/{impact_id}")
    assert detail.status_code == 200 and detail.json()["summary"] == record["summary"]
    candidates = client.get(f"/api/v1/impacts/{impact_id}/candidates")
    assert candidates.status_code == 200
    assert [c["id"] for c in candidates.json()["candidates"]] == [candidate_id]

    # Persist a verification directly through the store and read it back.
    from traceimpact.models.impact import VerificationResult
    from traceimpact.storage.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / ".traceimpact" / "traceimpact.db")
    store.save_verification(
        VerificationResult(
            id="verif-api",
            project="api-impact",
            impact_id=impact_id,
            fix_candidate_id=candidate_id,
            verdict="resolved",
            resolved=True,
            fix_title="Restore index",
        )
    )
    store.close()

    verifications = client.get("/api/v1/verifications")
    assert verifications.status_code == 200
    items = verifications.json()["verifications"]
    assert [v["id"] for v in items] == ["verif-api"]
    assert items[0]["resolved"] is True
    assert client.get("/api/v1/verifications", params={"impact_id": "other"}).json()["verifications"] == []
    assert client.get("/api/v1/verifications", params={"candidate_id": candidate_id}).json()["verifications"]
    single = client.get("/api/v1/verifications/verif-api")
    assert single.status_code == 200
    assert single.json()["verdict"] == "resolved"
    # Candidate status is reflected in the impact detail overlay.
    assert client.get(f"/api/v1/impacts/{impact_id}").json()["fix_candidates"][0]["status"] == "verified_resolved"

    # Non-persisting analysis does not add a record.
    dry = client.post(
        "/api/v1/impact/analyze",
        json={"changed_files": ["README.md"], "include_code": False, "persist": False},
    )
    assert dry.status_code == 200
    assert dry.json()["changes"] == []
    assert len(client.get("/api/v1/impacts").json()["impacts"]) == 1

    deleted = client.delete(f"/api/v1/impacts/{impact_id}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True, "id": impact_id}
    assert client.get(f"/api/v1/impacts/{impact_id}").status_code == 404
    assert client.get("/api/v1/impacts").json()["impacts"] == []
    assert client.post("/api/v1/impact/analyze", json={"changed_files": "nope"}).status_code == 422
