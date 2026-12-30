"""Database adapter factory.

Adapters are selected by name in configuration (``database.adapter``). Only
PostgreSQL ships today; future adapters register here without touching the
analysis engine.
"""

from __future__ import annotations

from traceimpact.adapters.base import DatabaseAdapter, ExecutionMeasurement, RelationStats
from traceimpact.errors import UnsupportedDatabaseError


def create_adapter(
    url: str,
    *,
    adapter: str = "postgres",
    connect_timeout: int = 5,
    statement_timeout_ms: int = 120_000,
) -> DatabaseAdapter:
    """Instantiate a database adapter by name."""
    name = (adapter or "postgres").lower()
    if name in {"postgres", "postgresql", "pg"}:
        from traceimpact.adapters.postgres import PostgresAdapter

        return PostgresAdapter(
            url,
            connect_timeout=connect_timeout,
            statement_timeout_ms=statement_timeout_ms,
        )
    raise UnsupportedDatabaseError(
        f"Unsupported database adapter: {adapter!r}",
        hint="Supported adapters: postgres. MySQL and others are planned via the adapter interface.",
    )


__all__ = ["DatabaseAdapter", "ExecutionMeasurement", "RelationStats", "create_adapter"]
