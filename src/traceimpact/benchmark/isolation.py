"""Benchmark isolation providers.

TraceImpact supports three isolation modes:

* ``none``    – run against the configured database as-is (external DB).
* ``scratch`` – create a throw-away database on the same PostgreSQL server
                (fast, local-first; requires CREATEDB privilege).
* ``docker``  – start an ephemeral PostgreSQL container (best for CI).

Each provider is a context manager that yields a ready-to-use DSN.
"""

from __future__ import annotations

import re
import socket
import subprocess
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional
from urllib.parse import urlparse, urlunparse

import psycopg2
from psycopg2 import sql as pg_sql

from traceimpact.config import Config
from traceimpact.errors import IsolationError


def replace_database_in_dsn(dsn: str, database: str) -> str:
    """Return ``dsn`` with its database name replaced (URL or keyword DSN)."""
    if "://" in dsn:
        parsed = urlparse(dsn)
        return urlunparse(parsed._replace(path="/" + database))
    # key=value libpq DSN
    if re.search(r"\bdbname\s*=", dsn):
        return re.sub(r"\bdbname\s*=\s*\S+", f"dbname={database}", dsn)
    return dsn + f" dbname={database}"


def database_name_from_dsn(dsn: str) -> str:
    if "://" in dsn:
        parsed = urlparse(dsn)
        return parsed.path.lstrip("/") or "postgres"
    match = re.search(r"\bdbname\s*=\s*(\S+)", dsn)
    return match.group(1) if match else "postgres"


@dataclass
class IsolationInfo:
    mode: str
    dsn: str
    database: Optional[str] = None
    container_id: Optional[str] = None


class IsolationProvider:
    mode = "none"

    def __init__(self, config: Config, base_dsn: str) -> None:
        self.config = config
        self.base_dsn = base_dsn

    @contextmanager
    def session(self) -> Iterator[IsolationInfo]:
        yield IsolationInfo(mode=self.mode, dsn=self.base_dsn, database=database_name_from_dsn(self.base_dsn))


class NoneIsolation(IsolationProvider):
    mode = "none"


class ScratchIsolation(IsolationProvider):
    """Create a scratch database on the same server and drop it afterwards."""

    mode = "scratch"

    @contextmanager
    def session(self) -> Iterator[IsolationInfo]:
        scratch_db = f"traceimpact_{uuid.uuid4().hex[:10]}"
        admin_dsn = replace_database_in_dsn(self.base_dsn, self.config.isolation.database or "postgres")
        try:
            admin = psycopg2.connect(admin_dsn, connect_timeout=self.config.database.connect_timeout)
            admin.autocommit = True
        except psycopg2.Error as exc:
            raise IsolationError(
                f"Could not connect to maintenance database '{self.config.isolation.database}' to create a scratch database: {exc}",
                hint="Use isolation.mode: none to benchmark the target database directly, or grant CREATEDB.",
            ) from exc

        try:
            with admin.cursor() as cur:
                cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(scratch_db)))
        except psycopg2.Error as exc:
            admin.close()
            raise IsolationError(f"Could not create scratch database: {exc}") from exc

        dsn = replace_database_in_dsn(self.base_dsn, scratch_db)
        try:
            yield IsolationInfo(mode=self.mode, dsn=dsn, database=scratch_db)
        finally:
            if not self.config.isolation.keep:
                try:
                    with admin.cursor() as cur:
                        cur.execute(
                            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                            (scratch_db,),
                        )
                        cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(scratch_db)))
                except psycopg2.Error:
                    pass
            admin.close()


class DockerIsolation(IsolationProvider):
    """Start an ephemeral PostgreSQL Docker container for each benchmark session."""

    mode = "docker"

    def __init__(self, config: Config, base_dsn: str) -> None:
        super().__init__(config, base_dsn)

    @contextmanager
    def session(self) -> Iterator[IsolationInfo]:
        if not docker_available():
            raise IsolationError(
                "Docker is not available (daemon not running or CLI missing).",
                hint="Start Docker, or switch isolation.mode to 'scratch' or 'none'.",
            )
        image = self.config.isolation.docker_image
        container_name = f"traceimpact-{uuid.uuid4().hex[:10]}"
        password = "traceimpact"
        database = "traceimpact"
        cmd = [
            "docker", "run", "-d", "--rm",
            "--name", container_name,
            "-e", f"POSTGRES_PASSWORD={password}",
            "-e", "POSTGRES_USER=postgres",
            "-e", f"POSTGRES_DB={database}",
            "-p", "127.0.0.1::5432",
            image,
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise IsolationError(f"Failed to start Docker container: {exc}") from exc
        if result.returncode != 0:
            raise IsolationError(
                f"Docker failed to start {image}: {result.stderr.strip() or result.stdout.strip()}",
                hint=f"Make sure the image is available locally (docker pull {image}).",
            )
        container_id = result.stdout.strip()
        try:
            port = _docker_mapped_port(container_id)
            dsn = f"postgresql://postgres:{password}@127.0.0.1:{port}/{database}"
            _wait_for_postgres(dsn, timeout_s=self.config.isolation.startup_timeout_s)
            yield IsolationInfo(mode=self.mode, dsn=dsn, database=database, container_id=container_id)
        finally:
            if not self.config.isolation.keep:
                try:
                    subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, timeout=60, check=False)
                except (OSError, subprocess.SubprocessError):
                    pass


def docker_available() -> bool:
    """Return True if the Docker daemon is reachable."""
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=10, check=False)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker_mapped_port(container_id: str) -> int:
    deadline = time.time() + 15
    while time.time() < deadline:
        result = subprocess.run(
            ["docker", "port", container_id, "5432/tcp"], capture_output=True, text=True, timeout=15, check=False
        )
        if result.returncode == 0 and result.stdout.strip():
            line = result.stdout.strip().splitlines()[0]
            match = re.search(r":(\d+)$", line)
            if match:
                return int(match.group(1))
        time.sleep(0.3)
    raise IsolationError("Could not determine the mapped PostgreSQL port of the Docker container.")


def _wait_for_postgres(dsn: str, *, timeout_s: int = 60) -> None:
    deadline = time.time() + timeout_s
    last_error: Optional[Exception] = None
    while time.time() < deadline:
        try:
            conn = psycopg2.connect(dsn, connect_timeout=2)
            conn.close()
            return
        except psycopg2.Error as exc:
            last_error = exc
            time.sleep(0.5)
    raise IsolationError(f"PostgreSQL container did not become ready within {timeout_s}s: {last_error}")


def create_isolation(config: Config, base_dsn: str) -> IsolationProvider:
    """Factory selecting an isolation provider from configuration."""
    mode = (config.isolation.mode or "none").lower()
    if mode == "none":
        return NoneIsolation(config, base_dsn)
    if mode == "scratch":
        return ScratchIsolation(config, base_dsn)
    if mode == "docker":
        return DockerIsolation(config, base_dsn)
    raise IsolationError(
        f"Unknown isolation mode: {mode!r}",
        hint="Supported modes: none, scratch, docker.",
    )


def free_port() -> int:
    """Return an available localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
