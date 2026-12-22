"""Tests for the optional FastAPI application (read endpoints and error handling)."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from planguard.analysis.statistics import latency_stats  # noqa: E402
from planguard.api.app import create_app  # noqa: E402
from planguard.models.benchmark import BenchmarkRun, QueryMetrics  # noqa: E402
from planguard.models.regression import ComparisonReport  # noqa: E402
from planguard.storage.ids import baseline_from_metrics  # noqa: E402
from planguard.storage.sqlite_store import SQLiteStore  # noqa: E402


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
    monkeypatch.delenv("PLANGUARD_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config_path = tmp_path / "planguard.yml"
    config_path.write_text(
        "project: api-test\n"
        "database:\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .planguard/planguard.db\n",
        encoding="utf-8",
    )
    store = SQLiteStore(tmp_path / ".planguard" / "planguard.db")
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
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "project": "api-test", "version": "0.1.0"}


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
    assert "PlanGuard Report" in html.text
    assert "api-test" in html.text

    markdown = client.get("/api/v1/report/latest", params={"format": "markdown"})
    assert markdown.status_code == 200
    assert markdown.headers["content-type"].startswith("text/plain")
    assert markdown.text.startswith("# PlanGuard Report")

    as_json = client.get("/api/v1/report/latest", params={"format": "json"})
    assert as_json.status_code == 200
    payload = as_json.json()
    assert payload["run"]["id"] == "run-1"
    assert payload["comparison"]["verdict"] == "pass"

    invalid = client.get("/api/v1/report/latest", params={"format": "pdf"})
    assert invalid.status_code == 422


def test_latest_report_without_runs_returns_404(project, tmp_path):
    config_path = tmp_path / "empty.yml"
    config_path.write_text("project: empty\nmetadata:\n  path: .planguard/empty.db\n", encoding="utf-8")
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
