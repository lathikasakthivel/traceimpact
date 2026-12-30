"""Tests for first-run onboarding, URL validation and diagnostics."""

from __future__ import annotations

import importlib
import io
import os

import pytest
from click.testing import CliRunner
from rich.console import Console

from traceimpact.cli.helpers import console as helpers_console
from traceimpact.cli.main import cli
from traceimpact.discovery import connection_failure_hint, validate_database_url
from traceimpact.errors import ConfigurationError


class _Capture:
    def __init__(self) -> None:
        self.buffer = io.StringIO()
        self.console = Console(file=self.buffer, width=200, force_terminal=False, color_system=None)

    def text(self) -> str:
        return self.buffer.getvalue()


@pytest.fixture
def capture_console(monkeypatch):
    cap = _Capture()
    modules = [helpers_console.__module__]
    for name in (
        "traceimpact.cli.main",
        "traceimpact.cli.commands.core",
        "traceimpact.cli.commands.scan",
    ):
        modules.append(name)
    for name in modules:
        module = importlib.import_module(name)
        if hasattr(module, "console"):
            monkeypatch.setattr(module, "console", cap.console)
    return cap


def invoke(*args: str):
    return CliRunner().invoke(cli, list(args))


def test_validate_database_url_normalizes_supported_postgres_spellings():
    assert validate_database_url("postgresql://u:p@localhost:5432/db") == "postgresql://u:p@localhost:5432/db"
    assert validate_database_url("postgres://u@host/db") == "postgresql://u@host/db"
    assert (
        validate_database_url("postgresql+psycopg://u:p@localhost/db")
        == "postgresql://u:p@localhost/db"
    )
    assert (
        validate_database_url("postgresql:///db?host=/var/run/postgresql")
        == "postgresql:///db?host=/var/run/postgresql"
    )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "mysql://user:supersecret@localhost/db",
        "sqlite:///tmp/test.db",
        "postgresql://user:supersecret@/db",
        "postgresql://user:supersecret@localhost:5432",
        "postgresql://user:supersecret@localhost:notaport/db",
        "not a url",
    ],
)
def test_validate_database_url_rejects_unusable_input_without_leaking_password(value):
    with pytest.raises(ConfigurationError) as excinfo:
        validate_database_url(value, source="--database-url")
    message = str(excinfo.value)
    assert "--database-url" in message
    assert "supersecret" not in message
    assert excinfo.value.hint


def test_connection_failure_hint_maps_common_postgres_errors():
    cases = {
        'FATAL: password authentication failed for user "app"': "username/password",
        "could not connect to server: Connection refused": "running",
        "connection timed out": "timeout",
        'database "shop" does not exist': "database name",
        'role "app" does not exist': "role",
        "could not translate host name": "host name",
        "SSL error: certificate verify failed": "sslmode",
        "FATAL: sorry, too many clients already": "max_connections",
        "some unrecognized failure": "traceimpact doctor",
    }
    for error, expected in cases.items():
        assert expected in connection_failure_hint(error).lower()


def test_init_validates_database_url_and_prints_platform_specific_next_steps(tmp_path, monkeypatch, capture_console):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)

    bad = tmp_path / "bad"
    result = invoke("init", "--dir", str(bad), "--database-url", "mysql://u:topsecret@h/db")
    text = result.output + capture_console.text()
    assert result.exit_code == 2
    assert "PostgreSQL URL" in text
    assert "topsecret" not in text
    assert not (bad / "traceimpact.yml").exists()

    capture_console.buffer.seek(0)
    capture_console.buffer.truncate(0)
    good = tmp_path / "good"
    result = invoke("init", "--dir", str(good), "--database-url", "postgresql://u@localhost:5432/db")
    text = result.output + capture_console.text()
    assert result.exit_code == 0, text
    assert "Next steps" in text
    assert "traceimpact doctor" in text
    assert "traceimpact benchmark --label main" in text
    assert "traceimpact check --baseline main" in text
    if os.name == "nt":
        assert "$env:TRACEIMPACT_DATABASE_URL" in text
    else:
        assert "export TRACEIMPACT_DATABASE_URL" in text


def test_scan_rejects_invalid_database_override_with_exit_code_2(tmp_path, capture_console):
    project = tmp_path / "p"
    project.mkdir()
    result = invoke("scan", "--dir", str(project), "--db", "http://example.com/db")
    assert result.exit_code == 2
    assert "PostgreSQL URL" in (result.output + capture_console.text())


def test_doctor_reports_platform_policy_and_url_guidance(tmp_path, monkeypatch, capture_console):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    project = tmp_path / "p"
    assert invoke("init", "--dir", str(project), "--no-example").exit_code == 0
    capture_console.buffer.seek(0)
    capture_console.buffer.truncate(0)
    result = invoke(
        "doctor",
        "--config",
        str(project / "traceimpact.yml"),
        "--db",
        "not-a-postgres-url",
    )
    text = result.output + capture_console.text()
    assert result.exit_code == 0, text
    assert "Platform" in text
    assert "Benchmark policy" in text
    assert "cache_mode" in text
    assert "Database URL" in text
    assert "PostgreSQL URL" in text
    assert "local-first" in text
