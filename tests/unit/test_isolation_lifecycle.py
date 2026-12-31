"""Failure-path and lifecycle tests for Docker/scratch isolation helpers."""

from __future__ import annotations

import subprocess

import psycopg2
import pytest

from traceimpact.benchmark import isolation as iso
from traceimpact.benchmark.isolation import (
    DockerIsolation,
    ScratchIsolation,
    _docker_mapped_port,
    _parse_mapped_port,
    _wait_for_postgres,
    docker_available,
    docker_unavailable_reason,
)
from traceimpact.config import Config
from traceimpact.errors import IsolationError


def _completed(cmd, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)


class _FakeCursor:
    def __init__(self, admin):
        self.admin = admin

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        if self.admin.fail_on and self.admin.fail_on(statement, params):
            raise psycopg2.OperationalError(f"simulated failure password={self.admin.secret}")
        if hasattr(statement, "_wrapped"):
            text = repr(statement)
        else:
            text = str(statement)
        self.admin.statements.append((text, params))

    def fetchone(self):
        return self.admin.fetchone


class _FakeAdmin:
    def __init__(self, *, fail_on=None, fetchone=(1,), secret="s3cret"):
        self.closed = False
        self.statements = []
        self.fail_on = fail_on
        self.fetchone = fetchone
        self.secret = secret

    def cursor(self):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


class _FakeConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def _config(**isolation):
    base = {"mode": "docker", "startup_timeout_s": 5}
    base.update(isolation)
    return Config(isolation=base)


# ---------------------------------------------------------------------------
# Docker availability helpers
# ---------------------------------------------------------------------------


def test_docker_unavailable_reason_handles_missing_cli_and_timeouts(monkeypatch):
    def missing(cmd, **kwargs):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(iso, "_run_subprocess", missing)
    assert "not found" in docker_unavailable_reason()
    assert docker_available() is False

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(iso, "_run_subprocess", timeout)
    assert "timed out" in docker_unavailable_reason()
    assert docker_available() is False

    def failed(cmd, **kwargs):
        return _completed(cmd, 1, stderr="daemon error password=topsecret")

    monkeypatch.setattr(iso, "_run_subprocess", failed)
    reason = docker_unavailable_reason()
    assert "exit code 1" in reason
    assert "topsecret" not in reason
    assert "***" in reason
    assert docker_available() is False

    monkeypatch.setattr(iso, "_run_subprocess", lambda cmd, **kw: _completed(cmd, 0, stdout="ok"))
    assert docker_available() is True
    assert docker_unavailable_reason() == "docker daemon reachable"


# ---------------------------------------------------------------------------
# Docker session lifecycle
# ---------------------------------------------------------------------------


def _docker_success_runner(log, *, run_result=None, rm_result=None, port_output="127.0.0.1:55432\n"):
    def fake_run(cmd, *, timeout, text=True, env=None):
        log.append((list(cmd), env))
        if cmd[:2] == ["docker", "run"]:
            if run_result is not None:
                return run_result(cmd)
            return _completed(cmd, 0, stdout="container123\n")
        if cmd[:2] == ["docker", "port"]:
            return _completed(cmd, 0, stdout=port_output)
        if cmd[:3] == ["docker", "rm", "-f"]:
            if rm_result is not None:
                return rm_result(cmd)
            return _completed(cmd, 0, stdout=cmd[-1] + "\n")
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, 0, stdout="running|0|\n")
        if cmd[:2] == ["docker", "logs"]:
            return _completed(cmd, 0, stdout="ready\n")
        raise AssertionError(f"unexpected docker call: {cmd}")

    return fake_run


def test_docker_session_starts_waits_and_removes_container_without_exposing_password(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    monkeypatch.setattr(iso, "secrets", type("S", (), {"token_hex": staticmethod(lambda n: "a" * 32)})())
    log = []
    monkeypatch.setattr(iso, "_run_subprocess", _docker_success_runner(log))
    closed = []
    monkeypatch.setattr(
        iso.psycopg2,
        "connect",
        lambda dsn, connect_timeout=0: closed.append((dsn, connect_timeout)) or _FakeConn(),
    )

    with DockerIsolation(_config(), "postgresql://postgres@localhost:5432/postgres").session() as info:
        assert info.mode == "docker"
        assert info.database == "traceimpact"
        assert info.container_id == "container123"
        assert info.dsn == "postgresql://postgres:" + "a" * 32 + "@127.0.0.1:55432/traceimpact"

    run_cmd, run_env = log[0]
    assert "--rm" not in run_cmd
    assert "POSTGRES_PASSWORD" in run_cmd
    assert "a" * 32 not in " ".join(run_cmd)
    assert run_env["POSTGRES_PASSWORD"] == "a" * 32
    assert any(cmd[:3] == ["docker", "rm", "-f"] and cmd[-1] == "container123" for cmd, _ in log)
    assert closed and closed[0][0] == info.dsn
    assert not any(cmd[:2] == ["docker", "logs"] for cmd, _ in log)


def test_docker_session_cleans_up_after_body_exception(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(iso, "_run_subprocess", _docker_success_runner(log))
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with pytest.raises(RuntimeError, match="body failed"):
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            raise RuntimeError("body failed")

    assert any(cmd[:3] == ["docker", "rm", "-f"] and cmd[-1] == "container123" for cmd, _ in log)


def test_docker_session_cleans_up_on_keyboard_interrupt(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(iso, "_run_subprocess", _docker_success_runner(log))
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with pytest.raises(KeyboardInterrupt):
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            raise KeyboardInterrupt()

    assert any(cmd[:3] == ["docker", "rm", "-f"] and cmd[-1] == "container123" for cmd, _ in log)


def test_docker_cleanup_failure_does_not_mask_keyboard_interrupt(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(
        iso,
        "_run_subprocess",
        _docker_success_runner(log, rm_result=lambda cmd: _completed(cmd, 1, stderr="rm failed")),
    )
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with pytest.raises(KeyboardInterrupt):
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            raise KeyboardInterrupt()

    assert any(cmd[:3] == ["docker", "rm", "-f"] for cmd, _ in log)


def test_docker_session_reports_cleanup_failure_after_success(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    monkeypatch.setattr(iso, "secrets", type("S", (), {"token_hex": staticmethod(lambda n: "b" * 32)})())
    log = []
    monkeypatch.setattr(
        iso,
        "_run_subprocess",
        _docker_success_runner(
            log,
            rm_result=lambda cmd: _completed(cmd, 1, stderr="cannot remove password=" + "b" * 32),
        ),
    )
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with pytest.raises(IsolationError, match="Failed to remove Docker container") as excinfo:
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            pass
    assert "b" * 32 not in str(excinfo.value)
    assert "docker rm -f <container>" in str(excinfo.value)


def test_docker_cleanup_failure_does_not_mask_body_exception(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(
        iso,
        "_run_subprocess",
        _docker_success_runner(log, rm_result=lambda cmd: _completed(cmd, 1, stderr="rm failed")),
    )
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with pytest.raises(RuntimeError, match="body failed"):
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            raise RuntimeError("body failed")


def test_docker_keep_preserves_ready_container_but_removes_startup_failures(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(iso, "_run_subprocess", _docker_success_runner(log))
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: _FakeConn())

    with DockerIsolation(_config(keep=True), "postgresql://u@h/db").session() as info:
        assert info.container_id == "container123"
    # A ready container is kept for debugging after the session ends.
    assert not any(cmd[:2] == ["docker", "rm"] for cmd, _ in log)

    log.clear()
    with pytest.raises(RuntimeError):
        with DockerIsolation(_config(keep=True), "postgresql://u@h/db").session():
            raise RuntimeError("boom")
    assert not any(cmd[:2] == ["docker", "rm"] for cmd, _ in log)

    # Startup failures never honour keep: leaked failed containers are removed.
    log.clear()
    monkeypatch.setattr(
        iso,
        "_run_subprocess",
        _docker_success_runner(log, run_result=lambda cmd: _completed(cmd, 125, stderr="bad image")),
    )
    with pytest.raises(IsolationError):
        with DockerIsolation(_config(keep=True), "postgresql://u@h/db").session():
            pass
    assert any(cmd[:3] == ["docker", "rm", "-f"] for cmd, _ in log)


def test_docker_run_timeout_attempts_cleanup_and_returns_actionable_error(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []

    def fake_run(cmd, *, timeout, text=True, env=None):
        log.append(list(cmd))
        if cmd[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(cmd, timeout)
        if cmd[:3] == ["docker", "rm", "-f"]:
            return _completed(cmd, 0)
        raise AssertionError(cmd)

    monkeypatch.setattr(iso, "_run_subprocess", fake_run)

    with pytest.raises(IsolationError, match="Docker timed out") as excinfo:
        with DockerIsolation(_config(startup_timeout_s=2), "postgresql://u@h/db").session():
            pass
    text = str(excinfo.value)
    assert "docker pull postgres:16" in text
    assert any(cmd[:3] == ["docker", "rm", "-f"] and cmd[-1].startswith("traceimpact-") for cmd in log)


def test_docker_run_failure_redacts_password_and_cleans_up(monkeypatch):
    secret = "c" * 32
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    monkeypatch.setattr(iso, "secrets", type("S", (), {"token_hex": staticmethod(lambda n: secret)})())
    log = []
    monkeypatch.setattr(
        iso,
        "_run_subprocess",
        _docker_success_runner(
            log,
            run_result=lambda cmd: _completed(
                cmd,
                125,
                stderr=f"pull failed: postgresql://postgres:{secret}@host/db password={secret}",
            ),
        ),
    )

    with pytest.raises(IsolationError, match="Docker failed to start image") as excinfo:
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            pass  # pragma: no cover
    text = str(excinfo.value)
    assert secret not in text
    assert "***" in text
    assert any(cmd[:3] == ["docker", "rm", "-f"] and cmd[-1].startswith("traceimpact-") for cmd, _ in log)


def test_docker_session_empty_container_id_fails_with_diagnostics_and_cleanup(monkeypatch):
    monkeypatch.setattr(iso, "docker_available", lambda: True)
    log = []
    monkeypatch.setattr(iso, "_run_subprocess", _docker_success_runner(log, run_result=lambda cmd: _completed(cmd, 0, stdout="")))

    with pytest.raises(IsolationError, match="returned no container id") as excinfo:
        with DockerIsolation(_config(), "postgresql://u@h/db").session():
            pass
    assert "Diagnostics:" in str(excinfo.value)
    assert any(cmd[:3] == ["docker", "rm", "-f"] for cmd, _ in log)


# ---------------------------------------------------------------------------
# Docker port/readiness polling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "output, expected",
    [
        ("127.0.0.1:55432\n", 55432),
        ("0.0.0.0:32768\n[::]:32768\n", 32768),
        ("[::1]:49153", 49153),
        ("", None),
        ("garbage", None),
        ("host:0", None),
        ("host:99999", None),
    ],
)
def test_parse_mapped_port(output, expected):
    assert _parse_mapped_port(output) == expected


def test_docker_mapped_port_early_exit_reports_redacted_diagnostics(monkeypatch):
    secret = "d" * 32
    calls = []

    def fake_run(cmd, *, timeout, text=True, env=None):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "port"]:
            return _completed(cmd, 1, stderr=f"port error {secret}")
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, 0, stdout="exited|137|oom\n")
        if cmd[:2] == ["docker", "logs"]:
            return _completed(cmd, 0, stdout=f"FATAL: password authentication failed for {secret}\n")
        raise AssertionError(cmd)

    monkeypatch.setattr(iso, "_run_subprocess", fake_run)
    with pytest.raises(IsolationError) as excinfo:
        _docker_mapped_port("cid", timeout_s=5, password=secret, container_name="traceimpact-x")
    text = str(excinfo.value)
    assert "exited before publishing a port" in text
    assert "status=exited" in text
    assert "exit=137" in text
    assert "Diagnostics:" in text
    assert "logs:" in text
    assert secret not in text
    assert "***" in text


def test_docker_mapped_port_timeout_reports_last_error_and_diagnostics(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(iso.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(iso.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    inspect_calls = []

    def fake_run(cmd, *, timeout, text=True, env=None):
        if cmd[:2] == ["docker", "port"]:
            return _completed(cmd, 0, stdout="garbage\n")
        if cmd[:2] == ["docker", "inspect"]:
            inspect_calls.append(list(cmd))
            return _completed(cmd, 0, stdout="running|0|\n")
        if cmd[:2] == ["docker", "logs"]:
            return _completed(cmd, 0, stdout="starting\n")
        raise AssertionError(cmd)

    monkeypatch.setattr(iso, "_run_subprocess", fake_run)
    with pytest.raises(IsolationError) as excinfo:
        _docker_mapped_port("cid", timeout_s=0.05, container_name="traceimpact-x")
    text = str(excinfo.value)
    assert "Timed out waiting for the mapped PostgreSQL port" in text
    assert "could not parse docker port output" in text
    assert "Diagnostics:" in text
    assert "starting" in text
    assert inspect_calls


def test_wait_for_postgres_timeout_redacts_credentials_and_includes_diagnostics(monkeypatch):
    secret = "e" * 32
    clock = [0.0]
    monkeypatch.setattr(iso.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(iso.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    attempts = []

    def fake_connect(dsn, connect_timeout=0):
        attempts.append((dsn, connect_timeout))
        raise psycopg2.OperationalError(
            f'connection to postgresql://postgres:{secret}@127.0.0.1:1/db failed: password={secret}'
        )

    monkeypatch.setattr(iso.psycopg2, "connect", fake_connect)

    def fake_run(cmd, *, timeout, text=True, env=None):
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, 0, stdout="running|0|\n")
        if cmd[:2] == ["docker", "logs"]:
            return _completed(cmd, 0, stdout=f"database system is starting; auth={secret}\n")
        raise AssertionError(cmd)

    monkeypatch.setattr(iso, "_run_subprocess", fake_run)
    with pytest.raises(IsolationError) as excinfo:
        _wait_for_postgres(
            f"postgresql://postgres:{secret}@127.0.0.1:1/db",
            timeout_s=0.05,
            container_id="cid",
            container_name="traceimpact-x",
            password=secret,
        )
    text = str(excinfo.value)
    assert "did not become ready" in text
    assert "Diagnostics:" in text
    assert "docker logs traceimpact-x" in text
    assert secret not in text
    assert "***" in text
    assert attempts


def test_wait_for_postgres_early_exit_reports_state_and_logs(monkeypatch):
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: (_ for _ in ()).throw(psycopg2.OperationalError("refused")))

    def fake_run(cmd, *, timeout, text=True, env=None):
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, 0, stdout="exited|1|entrypoint failed\n")
        if cmd[:2] == ["docker", "logs"]:
            return _completed(cmd, 0, stdout="init error\n")
        raise AssertionError(cmd)

    monkeypatch.setattr(iso, "_run_subprocess", fake_run)
    with pytest.raises(IsolationError) as excinfo:
        _wait_for_postgres("postgresql://postgres:p@127.0.0.1:1/db", timeout_s=2, container_id="cid", container_name="traceimpact-x")
    text = str(excinfo.value)
    assert "exited before becoming ready" in text
    assert "status=exited" in text
    assert "init error" in text


def test_wait_for_postgres_returns_when_connection_succeeds(monkeypatch):
    conn = _FakeConn()
    monkeypatch.setattr(iso.psycopg2, "connect", lambda dsn, connect_timeout=0: conn)
    _wait_for_postgres("postgresql://u:p@127.0.0.1:55432/db", timeout_s=2)
    assert conn.closed is True


# ---------------------------------------------------------------------------
# Scratch isolation lifecycle
# ---------------------------------------------------------------------------


def _scratch_provider(**isolation):
    settings = {"mode": "scratch", "database": "postgres"}
    settings.update(isolation)
    return ScratchIsolation(Config(isolation=settings), "postgresql://user:pass@localhost:5432/target")


def test_scratch_session_creates_and_drops_only_generated_database(monkeypatch):
    admin = _FakeAdmin()
    monkeypatch.setattr(iso, "_scratch_connection", lambda dsn, timeout: admin)

    with _scratch_provider().session() as info:
        assert info.mode == "scratch"
        assert info.database.startswith("traceimpact_")
        assert info.dsn.endswith("/" + info.database)

    texts = [text for text, _ in admin.statements]
    assert any("CREATE DATABASE" in text and info.database in text for text in texts)
    assert any("DROP DATABASE" in text and info.database in text for text in texts)
    assert any("pg_terminate_backend" in text for text in texts)
    assert not any("target" in text for text in texts)
    assert admin.closed is True


def test_scratch_session_drops_database_when_body_raises(monkeypatch):
    admin = _FakeAdmin()
    monkeypatch.setattr(iso, "_scratch_connection", lambda dsn, timeout: admin)

    with pytest.raises(RuntimeError, match="benchmark failed"):
        with _scratch_provider().session() as info:
            raise RuntimeError("benchmark failed")
    assert admin.closed is True
    assert any("DROP DATABASE" in text and info.database in text for text, _ in admin.statements)


def test_scratch_session_drops_database_on_keyboard_interrupt(monkeypatch):
    admin = _FakeAdmin()
    monkeypatch.setattr(iso, "_scratch_connection", lambda dsn, timeout: admin)

    with pytest.raises(KeyboardInterrupt):
        with _scratch_provider().session() as info:
            raise KeyboardInterrupt()
    assert admin.closed is True
    assert any("DROP DATABASE" in text and info.database in text for text, _ in admin.statements)


def test_scratch_session_keep_skips_drop_and_closes_admin(monkeypatch):
    admin = _FakeAdmin()
    monkeypatch.setattr(iso, "_scratch_connection", lambda dsn, timeout: admin)

    with _scratch_provider(keep=True).session() as info:
        pass
    assert admin.closed is True
    assert not any("DROP DATABASE" in text for text, _ in admin.statements)
    assert any("CREATE DATABASE" in text and info.database in text for text, _ in admin.statements)


def test_scratch_cleanup_failure_raises_redacted_isolation_error(monkeypatch):
    # Every (re)connect returns an admin whose DROP DATABASE fails; fetchone
    # returns a row so the outer retry path also attempts cleanup.
    admins = []

    def make_admin(dsn, timeout):
        admin = _FakeAdmin(fail_on=lambda stmt, params: "DROP DATABASE" in repr(stmt))
        admins.append(admin)
        return admin

    monkeypatch.setattr(iso, "_scratch_connection", make_admin)

    with pytest.raises(IsolationError, match="Failed to drop scratch database") as excinfo:
        with _scratch_provider().session():
            pass
    assert "s3cret" not in str(excinfo.value)
    assert "***" in str(excinfo.value)
    assert "DROP DATABASE IF EXISTS" in str(excinfo.value)
    assert len(admins) >= 2  # reconnect retry happened


def test_scratch_cleanup_failure_does_not_mask_body_exception(monkeypatch):
    def make_admin(dsn, timeout):
        return _FakeAdmin(fail_on=lambda stmt, params: "DROP DATABASE" in repr(stmt))

    monkeypatch.setattr(iso, "_scratch_connection", make_admin)
    with pytest.raises(RuntimeError, match="original failure"):
        with _scratch_provider().session():
            raise RuntimeError("original failure")


def test_scratch_connect_failure_reports_redacted_isolation_error(monkeypatch):
    def fail_connect(dsn, timeout):
        raise psycopg2.OperationalError("connection failed postgresql://user:pass@host/db password=pass")

    monkeypatch.setattr(iso, "_scratch_connection", fail_connect)
    with pytest.raises(IsolationError, match="Could not connect to maintenance database") as excinfo:
        with _scratch_provider().session():
            pass
    assert "user:pass" not in str(excinfo.value)
    assert "password=***" in str(excinfo.value)
    assert "grant CREATEDB" in str(excinfo.value)
