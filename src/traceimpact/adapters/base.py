"""Database adapter interface.

TraceImpact is PostgreSQL-first but database-extensible: the analysis engine,
regression scorer, storage and reporting layers depend on this abstract
interface, while each database adapter owns plan capture, execution, index
introspection and statistics collection.
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Optional

from traceimpact.errors import AdapterError
from traceimpact.models.index import ExistingIndex
from traceimpact.models.plan import PlanIR

if TYPE_CHECKING:  # pragma: no cover - typing only
    from traceimpact.impact.catalog import SchemaCatalog


@dataclass
class RelationStats:
    table: str
    estimated_rows: float = 0.0
    relation_pages: int = 0
    total_size_bytes: int = 0
    columns: list[str] = field(default_factory=list)


@dataclass
class ExecutionMeasurement:
    """Wall-clock measurement of one query execution."""

    latency_ms: float
    rows_returned: int = 0
    rowcount: int = 0
    execution_time_ms: Optional[float] = None
    planning_time_ms: Optional[float] = None


class DatabaseAdapter(ABC):
    """Abstract database adapter."""

    name: str = "base"
    dialect: str = "base"

    # -- lifecycle ---------------------------------------------------------
    @abstractmethod
    def connect(self) -> None:
        """Open the underlying connection."""

    @abstractmethod
    def close(self) -> None:
        """Close the underlying connection."""

    @abstractmethod
    def server_version(self) -> str:
        """Return a human-readable server version string."""

    # -- execution ---------------------------------------------------------
    @abstractmethod
    def explain(
        self,
        sql: str,
        params: Optional[dict[str, Any]] = None,
        *,
        analyze: bool = True,
        buffers: bool = True,
        verbose: bool = False,
        rollback: bool = True,
    ) -> PlanIR:
        """Capture and normalise an execution plan for ``sql``."""

    @abstractmethod
    def measure(self, sql: str, params: Optional[dict[str, Any]] = None) -> ExecutionMeasurement:
        """Execute ``sql`` and measure wall-clock latency."""

    @abstractmethod
    def execute(self, sql: str, params: Optional[dict[str, Any]] = None) -> list[tuple]:
        """Execute a statement and return all rows."""

    @abstractmethod
    def execute_script(self, sql_text: str) -> None:
        """Execute a multi-statement SQL script."""

    # -- introspection -----------------------------------------------------
    @abstractmethod
    def list_indexes(self, table: Optional[str] = None) -> list[ExistingIndex]:
        """List existing indexes (optionally for one table)."""

    @abstractmethod
    def relation_stats(self, table: str) -> RelationStats:
        """Return planner statistics and size for a relation."""

    @abstractmethod
    def has_extension(self, name: str) -> bool:
        """Return whether an extension is installed."""

    # -- schema introspection ---------------------------------------------
    def introspect_catalog(self, *, schemas: Optional[list[str]] = None) -> "SchemaCatalog":
        """Return the live schema as a :class:`SchemaCatalog`.

        Optional capability: adapters that cannot introspect raise
        :class:`AdapterError`. The default keeps third-party adapters that
        predate live drift detection backward compatible.
        """
        raise AdapterError(
            f"Adapter '{self.name}' does not support live schema introspection.",
            hint="Use a PostgreSQL adapter or compare migration SQL only.",
        )

    # -- helpers -----------------------------------------------------------
    def timed_execute(self, sql: str, params: Optional[dict[str, Any]] = None) -> ExecutionMeasurement:
        """Default wall-clock measurement helper for adapters."""
        start = time.perf_counter()
        rows = self.execute(sql, params)
        elapsed = (time.perf_counter() - start) * 1000.0
        return ExecutionMeasurement(latency_ms=elapsed, rows_returned=len(rows), rowcount=len(rows))
