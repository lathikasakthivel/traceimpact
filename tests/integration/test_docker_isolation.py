"""Live Docker isolation integration tests.

Requires a working Docker daemon (Linux containers). Set
``TRACEIMPACT_REQUIRE_DOCKER=1`` in CI to turn missing Docker into a hard
failure instead of a skip.

Run with::

    TRACEIMPACT_REQUIRE_DOCKER=1 pytest -q -m integration tests/integration/test_docker_isolation.py
"""

from __future__ import annotations

import os
import subprocess
import uuid
from pathlib import Path

import psycopg2
import pytest

from traceimpact.benchmark.isolation import (
    DockerIsolation,
    docker_available,
    docker_unavailable_reason,
)
from traceimpact.benchmark.orchestrator import run_benchmark
from traceimpact.cli.helpers import resolve_queries
from traceimpact.config import Config, load_config
from traceimpact.errors import IsolationError

pytestmark = pytest.mark.integration

REQUIRE_DOCKER = os.environ.get("TRACEIMPACT_REQUIRE_DOCKER", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
IMAGE = os.environ.get("TRACEIMPACT_TEST_DOCKER_IMAGE", "postgres:16")
# The Docker provider ignores the configured database host; pointing at an
# unreachable port proves the benchmark never falls back to mutating it.
UNREACHABLE_DSN = "postgresql://postgres:postgres@127.0.0.1:1/must_not_be_touched"

SCHEMA_SQL = """
CREATE TABLE orders (
    id integer PRIMARY KEY,
    customer_id integer NOT NULL,
    status text NOT NULL,
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL
);
"""

SEED_SQL = """
INSERT INTO orders (id, customer_id, status, total, created_at)
SELECT g,
       (g % 200) + 1,
       (ARRAY['paid', 'pending', 'shipped', 'cancelled'])[(g % 4) + 1],
       ((g % 500) + 10)::numeric(10, 2),
       now() - ((g % 365) || ' days')::interval
FROM generate_series(1, 500) g;
ANALYZE orders;
"""

QUERIES_SQL = """-- name: orders_by_customer
-- params: customer_id=5
SELECT id, status, total, created_at
FROM orders
WHERE customer_id = :customer_id
ORDER BY created_at DESC
LIMIT 10;
"""


@pytest.fixture(scope="session", autouse=True)
def require_docker():
    if docker_available():
        return
    reason = docker_unavailable_reason()
    message = f"Docker is not available for integration tests: {reason}"
    if REQUIRE_DOCKER:
        pytest.fail(message + " (TRACEIMPACT_REQUIRE_DOCKER=1)")
    pytest.skip(message)


def _docker_run(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _container_names() -> set[str]:
    result = _docker_run("ps", "-a", "--format", "{{.Names}}")
    assert result.returncode == 0, result.stderr
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _inspect_exists(container_id: str) -> bool:
    result = _docker_run("inspect", "--format", "{{.State.Status}}", container_id)
    return result.returncode == 0


def _config(*, keep: bool = False, image: str = IMAGE, timeout: int = 90) -> Config:
    return Config(
        isolation={
            "mode": "docker",
            "docker_image": image,
            "keep": keep,
            "startup_timeout_s": timeout,
        }
    )


def _write_project(tmp_path: Path) -> Path:
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_schema.sql").write_text(SCHEMA_SQL, encoding="utf-8")
    (tmp_path / "seed.sql").write_text(SEED_SQL, encoding="utf-8")
    (tmp_path / "queries.sql").write_text(QUERIES_SQL, encoding="utf-8")
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: docker-isolation-integration\n"
        "database:\n"
        f"  url: {UNREACHABLE_DSN}\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  store: sqlite\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  iterations: 1\n"
        "  warmup: 0\n"
        "  concurrency: 1\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  seed_sql: seed.sql\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        "  mode: docker\n"
        f"  docker_image: {IMAGE}\n"
        "  startup_timeout_s: 90\n"
        "  keep: false\n",
        encoding="utf-8",
    )
    return config_path


def test_docker_session_start_readiness_cleanup_and_container_removal():
    before = _container_names()
    provider = DockerIsolation(_config(), UNREACHABLE_DSN)
    with provider.session() as info:
        assert info.mode == "docker"
        assert info.container_id
        assert info.dsn.startswith("postgresql://postgres:")
        assert "@127.0.0.1:" in info.dsn
        assert info.dsn.endswith("/traceimpact")
        container_id = info.container_id

        conn = psycopg2.connect(info.dsn, connect_timeout=5)
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE probe (id integer PRIMARY KEY, note text)")
                cur.execute("INSERT INTO probe VALUES (1, 'isolated')")
                cur.execute("SELECT note FROM probe WHERE id = 1")
                assert cur.fetchone()[0] == "isolated"
        finally:
            conn.close()

        # The container is running while the session is active.
        assert _inspect_exists(container_id) is True

    # Explicit teardown removes the container; no --rm container auto-leak.
    assert _inspect_exists(container_id) is False
    assert _container_names() == before


def test_docker_session_removes_container_when_body_raises():
    before = _container_names()
    provider = DockerIsolation(_config(), UNREACHABLE_DSN)
    with pytest.raises(RuntimeError, match="simulated benchmark failure"):
        with provider.session() as info:
            container_id = info.container_id
            assert _inspect_exists(container_id) is True
            raise RuntimeError("simulated benchmark failure")
    assert _inspect_exists(container_id) is False
    assert _container_names() == before


def test_docker_keep_leaves_container_for_inspection_then_manual_cleanup():
    before = _container_names()
    provider = DockerIsolation(_config(keep=True), UNREACHABLE_DSN)
    container_id = None
    try:
        with provider.session() as info:
            container_id = info.container_id
            assert container_id
        assert _inspect_exists(container_id) is True
    finally:
        if container_id:
            _docker_run("rm", "-f", container_id)
    assert _container_names() == before


def test_docker_benchmark_with_migrations_seed_cleans_up_isolated_container(tmp_path):
    config_path = _write_project(tmp_path)
    config = load_config(str(config_path))
    queries = resolve_queries(config)
    before = _container_names()

    runs = run_benchmark(config, queries)

    assert len(runs) == 1
    run = runs[0]
    assert run.metadata["isolation"] == "docker"
    assert [q.query_id for q in run.queries] == ["orders_by_customer"]
    assert all(q.error is None for q in run.queries), [q.error for q in run.queries]
    assert run.queries[0].rows_returned == 3  # customer_id=5 matches 3 seeded rows
    assert "orders" in run.metadata["database_context"]["relation_stats"]
    # The unreachable target DSN could only succeed because migrations/seed/query
    # ran inside the throw-away Docker PostgreSQL container.
    assert _container_names() == before


def test_docker_invalid_image_fails_cleanly_without_leaking_container():
    before = _container_names()
    missing_image = f"traceimpact-missing-image-{uuid.uuid4().hex[:8]}:never"
    provider = DockerIsolation(_config(image=missing_image, timeout=30), UNREACHABLE_DSN)
    with pytest.raises(IsolationError) as excinfo:
        with provider.session():
            pass  # pragma: no cover - startup must fail
    text = str(excinfo.value)
    assert missing_image in text
    assert "Docker failed to start image" in text or "Docker timed out" in text
    assert "docker pull" in text
    assert _container_names() == before
