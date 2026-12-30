"""Security tests for traceimpact serve and the optional FastAPI app."""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from click.testing import CliRunner  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from traceimpact.api.app import create_app  # noqa: E402
from traceimpact.cli.main import cli  # noqa: E402
from traceimpact.errors import ConfigurationError  # noqa: E402

TOKEN = "traceimpact-test-token-0123456789"


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_API_TOKEN", raising=False)
    path = tmp_path / "traceimpact.yml"
    path.write_text("project: api-security\n", encoding="utf-8")
    return path


def _invoke(*args: str):
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    result = runner.invoke(cli, list(args))
    combined = (result.output or "") + (getattr(result, "stderr", "") or "")
    return result, combined


def test_local_default_app_still_works_without_token(config_path: Path):
    client = TestClient(create_app(str(config_path)))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_bearer_token_protects_all_routes(config_path: Path):
    app = create_app(str(config_path), api_token=TOKEN)
    client = TestClient(app)

    missing = client.get("/health")
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert "TEST" not in missing.text

    wrong = client.get("/health", headers={"Authorization": "Bearer wrong-token"})
    assert wrong.status_code == 401
    malformed = client.get("/health", headers={"Authorization": f"Basic {TOKEN}"})
    assert malformed.status_code == 401

    allowed = client.get("/health", headers={"Authorization": f"Bearer {TOKEN}"})
    assert allowed.status_code == 200
    assert client.get("/api/v1/baselines").status_code == 401
    assert client.get("/api/v1/baselines", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/docs").status_code == 401


def test_token_from_environment_and_require_auth(config_path: Path, monkeypatch):
    monkeypatch.setenv("TRACEIMPACT_API_TOKEN", TOKEN)
    client = TestClient(create_app(str(config_path)))
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200

    monkeypatch.delenv("TRACEIMPACT_API_TOKEN", raising=False)
    with pytest.raises(ConfigurationError, match="authentication is required"):
        create_app(str(config_path), require_auth=True)


def test_docs_can_be_disabled(config_path: Path):
    client = TestClient(create_app(str(config_path), enable_docs=False))
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/health").status_code == 200


def test_cors_requires_explicit_origins_and_handles_preflight(config_path: Path):
    with pytest.raises(ConfigurationError, match="Wildcard CORS"):
        create_app(str(config_path), cors_origins=["*"])

    app = create_app(
        str(config_path),
        api_token=TOKEN,
        cors_origins=["https://trusted.example"],
    )
    client = TestClient(app)
    preflight = client.options(
        "/api/v1/baselines",
        headers={
            "Origin": "https://trusted.example",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == "https://trusted.example"

    untrusted = client.get(
        "/health",
        headers={"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"},
    )
    assert untrusted.status_code == 200
    assert "access-control-allow-origin" not in untrusted.headers


def test_trusted_host_validation(config_path: Path):
    client = TestClient(create_app(str(config_path)))
    assert client.get("/health", headers={"Host": "evil.example"}).status_code == 400
    allowed = TestClient(create_app(str(config_path), allowed_hosts=["api.internal"]))
    assert allowed.get("/health", headers={"Host": "api.internal"}).status_code == 200


def test_serve_refuses_remote_without_explicit_opt_in_and_token(config_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_API_TOKEN", raising=False)
    result, output = _invoke("serve", "--host", "0.0.0.0", "--config", str(config_path))
    assert result.exit_code == 2
    assert "Refusing to bind" in output
    assert "--allow-remote" in output

    result, output = _invoke(
        "serve", "--host", "0.0.0.0", "--allow-remote", "--config", str(config_path)
    )
    assert result.exit_code == 2
    assert "requires bearer-token authentication" in output

    monkeypatch.setenv("TRACEIMPACT_API_TOKEN", "too-short")
    result, output = _invoke(
        "serve", "--host", "0.0.0.0", "--allow-remote", "--config", str(config_path)
    )
    assert result.exit_code == 2
    assert "at least 16 characters" in output


def test_serve_local_and_remote_uvicorn_configuration(config_path: Path, monkeypatch):
    import traceimpact.cli.commands.serve as serve_module

    calls: list[dict] = []
    messages: list[str] = []

    def fake_run(app, **kwargs):
        calls.append({"app": app, **kwargs})

    fake_uvicorn = types.SimpleNamespace(run=fake_run)
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(
        serve_module,
        "console",
        types.SimpleNamespace(print=lambda *args, **kwargs: messages.append(" ".join(str(a) for a in args))),
    )
    monkeypatch.delenv("TRACEIMPACT_API_TOKEN", raising=False)

    result, output = _invoke(
        "serve", "--host", "127.0.0.1", "--port", "9123", "--no-docs", "--config", str(config_path)
    )
    assert result.exit_code == 0, output
    assert calls[-1]["host"] == "127.0.0.1"
    assert calls[-1]["port"] == 9123
    assert not any(getattr(route, "path", None) == "/docs" for route in calls[-1]["app"].routes)
    assert "no auth token set" in messages[-1]

    monkeypatch.setenv("TRACEIMPACT_API_TOKEN", TOKEN)
    result, output = _invoke(
        "serve",
        "--host",
        "0.0.0.0",
        "--allow-remote",
        "--config",
        str(config_path),
    )
    assert result.exit_code == 0, output
    assert calls[-1]["host"] == "0.0.0.0"
    assert "bearer token required" in messages[-1]
    assert TOKEN not in messages[-1]


def test_serve_rejects_wildcard_cors_origin(config_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_API_TOKEN", raising=False)
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=lambda *a, **k: None))
    result, output = _invoke(
        "serve", "--config", str(config_path), "--allow-origin", "*"
    )
    assert result.exit_code == 2
    assert "Wildcard CORS" in output
