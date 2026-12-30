"""Benchmark isolation providers.

TraceImpact supports three isolation modes:

* ``none``    – run against the configured database as-is (external DB).
* ``scratch`` – create a throw-away database on the same PostgreSQL server
                (fast, local-first; requires CREATEDB privilege).
* ``docker``  – start an ephemeral PostgreSQL container (best for CI).

Each provider is a context manager that yields a ready-to-use DSN.

Docker lifecycle notes
----------------------
* A random per-session password is generated for every container; it is never
  written to logs, error messages or diagnostics (all captured output is
  redacted).
* Containers are started without ``--rm`` so diagnostics (``docker logs``) are
  still available when startup/readiness fails; they are always removed
  explicitly in ``finally`` for both normal exit and exceptions/interruptions.
* Startup, port discovery and readiness are bounded by
  ``isolation.startup_timeout_s`` and poll for early container exit.
"""

from __future__ import annotations

import math
import os
import re
import secrets
import socket
import subprocess
import sys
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

_DOCKER_DIAGNOSTIC_LIMIT = 4000
_DOCKER_LOG_TAIL = 120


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


def _redact(text: object, secrets_to_redact: tuple[str, ...] = ()) -> str:
    """Remove credentials from free-form output before putting it in errors."""
    value = "" if text is None else str(text)
    for secret in secrets_to_redact:
        if secret:
            value = value.replace(secret, "***")
    # Also redact URL passwords and libpq password=... values defensively.
    value = re.sub(r"(://[^:/@\s]+):([^@\s]+)@", r"\1:***@", value)
    value = re.sub(
        r"(password\s*=\s*)(?:'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"|[^\s&]+)",
        r"\1***",
        value,
        flags=re.IGNORECASE,
    )
    return value


def _truncate(text: str, limit: int = _DOCKER_DIAGNOSTIC_LIMIT) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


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


def _scratch_connection(admin_dsn: str, connect_timeout: int):
    conn = psycopg2.connect(admin_dsn, connect_timeout=max(1, int(connect_timeout or 5)))
    conn.autocommit = True
    return conn


def _drop_scratch_database(admin, admin_dsn: str, scratch_db: str, connect_timeout: int) -> Optional[str]:
    """Drop ``scratch_db`` using ``admin``; reconnect once if the handle died.

    Returns ``None`` on success or a redacted error description.
    """
    last_error: Optional[str] = None
    for attempt in range(2):
        conn = admin
        reconnect = attempt == 1 or conn is None or getattr(conn, "closed", False)
        try:
            if reconnect:
                conn = _scratch_connection(admin_dsn, connect_timeout)
                admin = conn
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid()",
                    (scratch_db,),
                )
                cur.execute(pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(pg_sql.Identifier(scratch_db)))
            return None
        except psycopg2.Error as exc:
            last_error = _truncate(_redact(exc))
            try:
                if conn is not None and not getattr(conn, "closed", False):
                    conn.close()
            except Exception:
                pass
            admin = None
            reconnect = True
    return last_error or "unknown error"


class ScratchIsolation(IsolationProvider):
    """Create a scratch database on the same server and drop it afterwards."""

    mode = "scratch"

    @contextmanager
    def session(self) -> Iterator[IsolationInfo]:
        scratch_db = f"traceimpact_{uuid.uuid4().hex[:10]}"
        maintenance_db = self.config.isolation.database or "postgres"
        admin_dsn = replace_database_in_dsn(self.base_dsn, maintenance_db)
        try:
            admin = _scratch_connection(admin_dsn, self.config.database.connect_timeout)
        except psycopg2.Error as exc:
            raise IsolationError(
                f"Could not connect to maintenance database '{maintenance_db}' to create a scratch database: "
                f"{_truncate(_redact(exc))}",
                hint="Use isolation.mode: none to benchmark the target database directly, or grant CREATEDB.",
            ) from None
        except (OSError, ValueError) as exc:
            raise IsolationError(
                f"Could not connect to maintenance database '{maintenance_db}': {type(exc).__name__}",
                hint="Check the database URL and that PostgreSQL is reachable.",
            ) from None

        created = False
        try:
            try:
                with admin.cursor() as cur:
                    cur.execute(pg_sql.SQL("CREATE DATABASE {}").format(pg_sql.Identifier(scratch_db)))
                created = True
            except psycopg2.Error as exc:
                raise IsolationError(
                    f"Could not create scratch database '{scratch_db}': {_truncate(_redact(exc))}",
                    hint="Grant CREATEDB to the configured role, or switch to isolation.mode: docker/none.",
                ) from None

            dsn = replace_database_in_dsn(self.base_dsn, scratch_db)
            try:
                yield IsolationInfo(mode=self.mode, dsn=dsn, database=scratch_db)
            finally:
                cleanup_error: Optional[str] = None
                if created and not self.config.isolation.keep:
                    cleanup_error = _drop_scratch_database(
                        admin, admin_dsn, scratch_db, self.config.database.connect_timeout
                    )
                try:
                    if admin is not None and not getattr(admin, "closed", False):
                        admin.close()
                except Exception:
                    pass
                if cleanup_error is not None and sys.exc_info()[0] is None:
                    raise IsolationError(
                        f"Failed to drop scratch database '{scratch_db}': {cleanup_error}",
                        hint=(
                            f"Drop it manually with: DROP DATABASE IF EXISTS \"{scratch_db}\"; "
                            "or set isolation.keep: true to inspect it."
                        ),
                    )
        except BaseException:
            # If anything failed after CREATE DATABASE but before entering the
            # yield above (or during cleanup with an active exception), make
            # sure the scratch database is not left behind.
            if created and not self.config.isolation.keep and sys.exc_info()[0] is not None:
                # In the normal yield path the finally block already attempted
                # cleanup; retry only if the database still exists.
                try:
                    if admin is None or getattr(admin, "closed", False):
                        admin = _scratch_connection(admin_dsn, self.config.database.connect_timeout)
                    with admin.cursor() as cur:
                        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (scratch_db,))
                        if cur.fetchone():
                            _drop_scratch_database(
                                admin, admin_dsn, scratch_db, self.config.database.connect_timeout
                            )
                except Exception:
                    pass
            raise


# ---------------------------------------------------------------------------
# Docker helpers
# ---------------------------------------------------------------------------


def _run_subprocess(
    cmd: list[str],
    *,
    timeout: float,
    text: bool = True,
    env: Optional[dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    kwargs: dict = {"capture_output": True, "timeout": timeout, "check": False}
    if text:
        kwargs["text"] = True
    if env is not None:
        kwargs["env"] = env
    return subprocess.run(cmd, **kwargs)


def docker_unavailable_reason() -> str:
    try:
        result = _run_subprocess(["docker", "info"], timeout=10)
    except FileNotFoundError:
        return "docker CLI not found in PATH"
    except subprocess.TimeoutExpired:
        return "docker info timed out (daemon not responding)"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__} while running docker info"
    if result.returncode == 0:
        return "docker daemon reachable"
    detail = _truncate(_redact((getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()), 400)
    return f"docker info failed with exit code {result.returncode}" + (f": {detail}" if detail else "")


# Backward-compatible private alias for internal/tests.
_docker_unavailable_reason = docker_unavailable_reason


def docker_available() -> bool:
    """Return True if the Docker daemon is reachable."""
    try:
        result = _run_subprocess(["docker", "info"], timeout=10)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker_inspect_state(container_id: str) -> tuple[Optional[str], Optional[str]]:
    """Return ``(status, detail)`` for a container, or ``(None, detail)``."""
    try:
        result = _run_subprocess(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}}|{{.State.ExitCode}}|{{.State.Error}}",
                container_id,
            ],
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"inspect failed: {type(exc).__name__}"
    if result.returncode != 0:
        detail = _truncate(_redact((result.stderr or result.stdout or "").strip()), 400)
        return None, f"inspect exit {result.returncode}" + (f": {detail}" if detail else "")
    line = (result.stdout or "").strip().splitlines()[0] if (result.stdout or "").strip() else ""
    parts = line.split("|", 2)
    status = parts[0].strip().lower() if parts else ""
    exit_code = parts[1].strip() if len(parts) > 1 else ""
    error = parts[2].strip() if len(parts) > 2 else ""
    detail_parts = [p for p in (f"status={status}" if status else "", f"exit={exit_code}" if exit_code else "", error) if p]
    return status or None, "; ".join(detail_parts)


def _docker_diagnostics(
    container_ref: str,
    *,
    password: str = "",
    container_name: str = "",
    include_logs: bool = True,
) -> str:
    """Collect redacted container state and recent logs for error messages."""
    parts: list[str] = []
    if container_name:
        parts.append(f"container={container_name}")
    status, detail = _docker_inspect_state(container_ref)
    if detail:
        parts.append(f"state: {detail}")
    if include_logs:
        try:
            logs = _run_subprocess(
                ["docker", "logs", "--tail", str(_DOCKER_LOG_TAIL), container_ref],
                timeout=10,
            )
            output = ((getattr(logs, "stdout", "") or "") + "\n" + (getattr(logs, "stderr", "") or "")).strip()
            if output:
                parts.append("logs:\n" + _truncate(_redact(output, (password,)), 2500))
            elif logs.returncode != 0:
                parts.append(
                    "logs unavailable: "
                    + _truncate(_redact((getattr(logs, "stderr", "") or "").strip(), (password,)), 400)
                )
        except (OSError, subprocess.SubprocessError) as exc:
            parts.append(f"logs unavailable: {type(exc).__name__}")
    return "\n".join(parts)


def _docker_remove(target: str, *, password: str = "") -> Optional[str]:
    """Force-remove a container; returns a redacted error string on failure."""
    if not target:
        return None
    try:
        result = _run_subprocess(["docker", "rm", "-f", target], timeout=60)
    except subprocess.TimeoutExpired:
        return "docker rm timed out after 60s"
    except (OSError, subprocess.SubprocessError) as exc:
        return f"docker rm failed: {type(exc).__name__}"
    if result.returncode == 0:
        return None
    stderr = _redact((getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip(), (password,))
    if "no such container" in stderr.lower():
        return None
    return _truncate(f"docker rm exit {result.returncode}: {stderr}", 500)


class DockerIsolation(IsolationProvider):
    """Start an ephemeral PostgreSQL Docker container for each benchmark session."""

    mode = "docker"

    def __init__(self, config: Config, base_dsn: str) -> None:
        super().__init__(config, base_dsn)

    @contextmanager
    def session(self) -> Iterator[IsolationInfo]:
        if not docker_available():
            reason = docker_unavailable_reason()
            raise IsolationError(
                f"Docker is not available (daemon not running or CLI missing): {reason}",
                hint=(
                    "Start Docker (ensure the daemon can run Linux containers), or switch "
                    "isolation.mode to 'scratch' or 'none'. See docs/configuration.md."
                ),
            )

        image = self.config.isolation.docker_image
        container_name = f"traceimpact-{uuid.uuid4().hex[:10]}"
        # Per-session secret; never reuse a fixed password across containers.
        password = secrets.token_hex(16)
        database = "traceimpact"
        startup_timeout_s = max(1.0, float(self.config.isolation.startup_timeout_s or 60))

        cmd = [
            "docker",
            "run",
            "-d",
            # Deliberately no --rm: diagnostics (docker logs) must stay
            # available after failures; removal happens explicitly below.
            "--name",
            container_name,
            # Pass the password via the process environment rather than the
            # command line so it does not appear in process listings.
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_USER=postgres",
            "-e",
            f"POSTGRES_DB={database}",
            "-p",
            "127.0.0.1::5432",
            image,
        ]
        run_env = dict(os.environ)
        run_env["POSTGRES_PASSWORD"] = password

        container_id: Optional[str] = None
        session_ready = False
        cleanup_error: Optional[str] = None
        diagnostics = ""

        def fail(message: str, *, hint: Optional[str] = None) -> IsolationError:
            detail = diagnostics or _docker_diagnostics(
                container_id or container_name,
                password=password,
                container_name=container_name,
                include_logs=container_id is not None,
            )
            text = _truncate(_redact(message, (password,)))
            if detail:
                text += f"\nDiagnostics:\n{_truncate(_redact(detail, (password,)))}"
            return IsolationError(text, hint=hint)

        try:
            run_timeout = max(startup_timeout_s, 60.0)
            try:
                result = _run_subprocess(cmd, timeout=run_timeout, env=run_env)
            except subprocess.TimeoutExpired:
                # A timed-out `docker run` may still create the container.
                _docker_remove(container_name, password=password)
                raise IsolationError(
                    f"Docker timed out after {run_timeout:g}s while starting image '{image}'.",
                    hint=(
                        "The image may still be pulling or Docker is unresponsive. "
                        f"Pre-pull it with: docker pull {image}; or raise isolation.startup_timeout_s."
                    ),
                ) from None
            except (OSError, subprocess.SubprocessError) as exc:
                raise IsolationError(
                    f"Failed to run Docker CLI while starting image '{image}': {type(exc).__name__}",
                    hint="Ensure the docker CLI is installed and on PATH.",
                ) from None

            if result.returncode != 0:
                raw = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
                message = _truncate(_redact(raw, (password,)), 2000)
                raise IsolationError(
                    f"Docker failed to start image '{image}' (exit {result.returncode}): {message}",
                    hint=(
                        f"Make sure the image is available (docker pull {image}) and that the port mapping "
                        "127.0.0.1::5432 is permitted."
                    ),
                )

            container_id = (result.stdout or "").strip().splitlines()[-1].strip() if (result.stdout or "").strip() else ""
            if not container_id:
                raise fail(
                    f"Docker started image '{image}' but returned no container id.",
                    hint="Check Docker daemon logs.",
                )

            # Port discovery + readiness share the configured startup budget.
            deadline = time.monotonic() + startup_timeout_s
            port = _docker_mapped_port(
                container_id,
                timeout_s=startup_timeout_s,
                password=password,
                container_name=container_name,
            )
            dsn = f"postgresql://postgres:{password}@127.0.0.1:{port}/{database}"
            remaining = max(0.1, deadline - time.monotonic())
            _wait_for_postgres(
                dsn,
                timeout_s=remaining,
                container_id=container_id,
                container_name=container_name,
                password=password,
            )
            session_ready = True
            yield IsolationInfo(mode=self.mode, dsn=dsn, database=database, container_id=container_id)
        finally:
            if container_id and (not self.config.isolation.keep or not session_ready):
                cleanup_error = _docker_remove(container_id, password=password)
            elif not container_id and not session_ready:
                # A container may exist under the generated name if `docker
                # run` was interrupted; remove it best-effort.
                cleanup_error = _docker_remove(container_name, password=password)
            if cleanup_error is not None and sys.exc_info()[0] is None:
                raise IsolationError(
                    f"Failed to remove Docker container '{container_name or container_id}': {cleanup_error}",
                    hint="Remove it manually with: docker rm -f <container>.",
                )


def _parse_mapped_port(output: str) -> Optional[int]:
    """Parse ``docker port`` output (IPv4 or IPv6 host:port)."""
    for raw_line in (output or "").strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.search(r":(\d+)\s*$", line)
        if not match:
            continue
        try:
            port = int(match.group(1))
        except ValueError:
            continue
        if 1 <= port <= 65535:
            return port
    return None


def _docker_mapped_port(
    container_id: str,
    *,
    timeout_s: float = 15,
    password: str = "",
    container_name: str = "",
) -> int:
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    last_error = "no port mapping returned yet"
    while True:
        try:
            result = _run_subprocess(
                ["docker", "port", container_id, "5432/tcp"],
                timeout=min(10.0, max(1.0, deadline - time.monotonic())),
            )
            if result.returncode == 0 and (result.stdout or "").strip():
                port = _parse_mapped_port(result.stdout)
                if port is not None:
                    return port
                last_error = "could not parse docker port output"
            else:
                last_error = _truncate(
                    _redact((getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip(), (password,)),
                    400,
                ) or f"docker port exit {result.returncode}"
        except subprocess.TimeoutExpired:
            last_error = "docker port timed out"
        except (OSError, subprocess.SubprocessError) as exc:
            last_error = f"docker port failed: {type(exc).__name__}"

        status, state_detail = _docker_inspect_state(container_id)
        if status in {"exited", "dead", "removing"}:
            diag = _docker_diagnostics(
                container_id, password=password, container_name=container_name, include_logs=True
            )
            raise IsolationError(
                _truncate(
                    _redact(
                        f"PostgreSQL Docker container exited before publishing a port ({state_detail or status}).\n"
                        f"Diagnostics:\n{diag}",
                        (password,),
                    ),
                    _DOCKER_DIAGNOSTIC_LIMIT + 500,
                ),
                hint=(
                    f"Check the image '{container_name or container_id}' logs and that it starts a PostgreSQL "
                    "server on port 5432."
                ),
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            diag = _docker_diagnostics(
                container_id, password=password, container_name=container_name, include_logs=True
            )
            raise IsolationError(
                _truncate(
                    _redact(
                        f"Timed out waiting for the mapped PostgreSQL port after {float(timeout_s):g}s "
                        f"({last_error}).\nDiagnostics:\n{diag}",
                        (password,),
                    ),
                    _DOCKER_DIAGNOSTIC_LIMIT + 500,
                ),
                hint="Pre-pull or inspect the image, or increase isolation.startup_timeout_s.",
            )
        time.sleep(min(0.3, remaining))


def _wait_for_postgres(
    dsn: str,
    *,
    timeout_s: float = 60,
    container_id: Optional[str] = None,
    container_name: str = "",
    password: str = "",
) -> None:
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    last_error = "no connection attempt completed"
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            conn = psycopg2.connect(dsn, connect_timeout=max(1, min(2, math.ceil(remaining))))
            conn.close()
            return
        except psycopg2.Error as exc:
            last_error = _truncate(_redact(exc, (password,)), 600)
        except (OSError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {_redact(exc, (password,))}"

        if container_id:
            status, state_detail = _docker_inspect_state(container_id)
            if status in {"exited", "dead", "removing"}:
                diag = _docker_diagnostics(
                    container_id, password=password, container_name=container_name, include_logs=True
                )
                raise IsolationError(
                    _truncate(
                        _redact(
                            f"PostgreSQL Docker container exited before becoming ready ({state_detail or status}).\n"
                            f"Diagnostics:\n{diag}",
                            (password,),
                        ),
                        _DOCKER_DIAGNOSTIC_LIMIT + 500,
                    ),
                    hint="Inspect the container logs above; the image must run PostgreSQL with the configured credentials.",
                )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.5, remaining))

    message = f"PostgreSQL did not become ready within {float(timeout_s):.2f}s: {last_error}"
    if container_id:
        diag = _docker_diagnostics(
            container_id, password=password, container_name=container_name, include_logs=True
        )
        message += f"\nDiagnostics:\n{diag}"
    raise IsolationError(
        _truncate(_redact(message, (password,)), _DOCKER_DIAGNOSTIC_LIMIT + 500),
        hint=(
            "Check connectivity/credentials and container logs"
            + (f" (docker logs {container_name})" if container_name else "")
            + "; increase isolation.startup_timeout_s if the server starts slowly."
        ),
    )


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
