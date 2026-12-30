"""Tests for benchmark isolation helpers and provider selection."""

from __future__ import annotations

import pytest

from traceimpact.benchmark.isolation import (
    DockerIsolation,
    NoneIsolation,
    ScratchIsolation,
    create_isolation,
    database_name_from_dsn,
    docker_available,
    free_port,
    replace_database_in_dsn,
)
from traceimpact.config import Config
from traceimpact.errors import IsolationError


def test_replace_database_in_url_dsn():
    assert (
        replace_database_in_dsn("postgresql://user:pass@localhost:5432/mydb?sslmode=require", "scratch")
        == "postgresql://user:pass@localhost:5432/scratch?sslmode=require"
    )
    assert replace_database_in_dsn("postgresql://localhost/postgres", "x") == "postgresql://localhost/x"
    assert replace_database_in_dsn("postgresql://localhost:5432", "x") == "postgresql://localhost:5432/x"


def test_replace_database_in_keyword_dsn():
    assert replace_database_in_dsn("host=localhost dbname=app user=pg", "scratch") == "host=localhost dbname=scratch user=pg"
    assert replace_database_in_dsn("host=localhost user=pg", "scratch") == "host=localhost user=pg dbname=scratch"


def test_database_name_from_dsn():
    assert database_name_from_dsn("postgresql://u:p@h:5432/mydb") == "mydb"
    assert database_name_from_dsn("postgresql://u:p@h:5432") == "postgres"
    assert database_name_from_dsn("host=h dbname=app") == "app"
    assert database_name_from_dsn("host=h") == "postgres"


def test_factory_selects_provider_and_rejects_unknown_mode():
    assert isinstance(create_isolation(Config(isolation={"mode": "none"}), "postgresql://h/db"), NoneIsolation)
    assert isinstance(create_isolation(Config(isolation={"mode": "scratch"}), "postgresql://h/db"), ScratchIsolation)
    assert isinstance(create_isolation(Config(isolation={"mode": "docker"}), "postgresql://h/db"), DockerIsolation)
    assert isinstance(create_isolation(Config(isolation={"mode": "SCRATCH"}), "postgresql://h/db"), ScratchIsolation)

    with pytest.raises(IsolationError, match="Unknown isolation mode"):
        create_isolation(Config(isolation={"mode": "teleport"}), "postgresql://h/db")


def test_none_isolation_yields_configured_dsn_unchanged():
    dsn = "postgresql://u:p@localhost:5432/mydb"
    provider = create_isolation(Config(isolation={"mode": "none"}), dsn)
    with provider.session() as info:
        assert info.mode == "none"
        assert info.dsn == dsn
        assert info.database == "mydb"
        assert info.container_id is None


def test_scratch_isolation_reports_unreachable_server_as_isolation_error():
    config = Config(
        database={"connect_timeout": 1},
        isolation={"mode": "scratch", "database": "postgres"},
    )
    provider = create_isolation(config, "postgresql://postgres@127.0.0.1:1/postgres")
    with pytest.raises(IsolationError, match="Could not connect to maintenance database"):
        with provider.session():
            pass  # pragma: no cover - connection must fail first


def test_free_port_returns_usable_port():
    port = free_port()
    assert isinstance(port, int)
    assert 1 <= port <= 65535


def test_docker_provider_raises_clear_error_when_docker_missing(monkeypatch):
    monkeypatch.setattr("traceimpact.benchmark.isolation.docker_available", lambda: False)
    provider = DockerIsolation(Config(isolation={"mode": "docker"}), "postgresql://h/db")
    with pytest.raises(IsolationError, match="Docker is not available"):
        with provider.session():
            pass  # pragma: no cover


@pytest.mark.integration
def test_docker_available_is_boolean():
    assert isinstance(docker_available(), bool)
