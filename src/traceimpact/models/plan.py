"""PlanIR — the database-agnostic execution-plan intermediate representation.

PostgreSQL ``EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`` output changes shape
between major versions. TraceImpact normalises every plan into :class:`PlanIR`
so comparison, diagnostics, regression scoring and reporting operate on a
stable structure.

The node model is intentionally database-agnostic in concept (node type,
relation, index, costs, actual metrics, buffers, children) while the
PostgreSQL adapter is responsible for populating it.
"""

from __future__ import annotations

import hashlib
from typing import Any, Iterator, Optional

from pydantic import BaseModel, Field

SCAN_NODE_TYPES = frozenset(
    {
        "Seq Scan",
        "Index Scan",
        "Index Only Scan",
        "Bitmap Heap Scan",
        "Bitmap Index Scan",
        "Tid Scan",
        "Tid Range Scan",
        "Sample Scan",
        "Function Scan",
        "Subquery Scan",
        "CTE Scan",
        "WorkTable Scan",
        "Foreign Scan",
        "Custom Scan",
        "Values Scan",
        "Table Function Scan",
        "Named Tuplestore Scan",
    }
)

JOIN_NODE_TYPES = frozenset({"Nested Loop", "Hash Join", "Merge Join"})


class PlanNode(BaseModel):
    """A single operator in an execution plan."""

    node_type: str
    path: str = ""

    # Object identifiers
    relation_name: Optional[str] = None
    alias: Optional[str] = None
    index_name: Optional[str] = None
    join_type: Optional[str] = None
    parent_relationship: Optional[str] = None
    cte_name: Optional[str] = None
    subplan_name: Optional[str] = None
    function_name: Optional[str] = None

    # Planner estimates
    startup_cost: float = 0.0
    total_cost: float = 0.0
    plan_rows: float = 0.0
    plan_width: int = 0

    # Actual execution metrics (None when EXPLAIN was run without ANALYZE)
    actual_startup_time: Optional[float] = None
    actual_total_time: Optional[float] = None
    actual_rows: Optional[float] = None
    actual_loops: Optional[float] = None

    # Buffer accounting
    shared_hit_blocks: Optional[int] = None
    shared_read_blocks: Optional[int] = None
    shared_dirtied_blocks: Optional[int] = None
    shared_written_blocks: Optional[int] = None
    local_hit_blocks: Optional[int] = None
    local_read_blocks: Optional[int] = None
    local_dirtied_blocks: Optional[int] = None
    local_written_blocks: Optional[int] = None
    temp_read_blocks: Optional[int] = None
    temp_written_blocks: Optional[int] = None

    # Filtering / conditions
    rows_removed_by_filter: Optional[float] = None
    rows_removed_by_join_filter: Optional[float] = None
    filter: Optional[str] = None
    index_cond: Optional[str] = None
    join_filter: Optional[str] = None
    hash_cond: Optional[str] = None

    # Algorithm / strategy details
    sort_key: Optional[list[str]] = None
    presorted_key: Optional[list[str]] = None
    group_key: Optional[list[str]] = None
    sort_method: Optional[str] = None
    strategy: Optional[str] = None
    partial_mode: Optional[str] = None
    scan_direction: Optional[str] = None
    index_cond_present: bool = False
    output: Optional[list[str]] = None

    # Relation statistics (populated when available)
    relation_blocks: Optional[int] = None

    # Preserve any adapter-specific fields we did not explicitly map.
    extra: dict[str, Any] = Field(default_factory=dict)

    children: list["PlanNode"] = Field(default_factory=list)

    # ------------------------------------------------------------------
    # Convenience properties
    # ------------------------------------------------------------------
    @property
    def is_scan(self) -> bool:
        return self.node_type in SCAN_NODE_TYPES or self.node_type.endswith(" Scan")

    @property
    def is_seq_scan(self) -> bool:
        return self.node_type == "Seq Scan"

    @property
    def is_index_scan(self) -> bool:
        return self.node_type in {"Index Scan", "Index Only Scan", "Bitmap Index Scan"}

    @property
    def is_bitmap_scan(self) -> bool:
        return self.node_type in {"Bitmap Heap Scan", "Bitmap Index Scan"}

    @property
    def is_join(self) -> bool:
        return self.node_type in JOIN_NODE_TYPES

    @property
    def is_sort(self) -> bool:
        return self.node_type in {"Sort", "Incremental Sort"}

    @property
    def is_hash(self) -> bool:
        return self.node_type in {"Hash", "Hash Join", "HashAggregate"}

    @property
    def is_aggregate(self) -> bool:
        return self.node_type in {"Aggregate", "HashAggregate", "GroupAggregate", "Partial HashAggregate"}

    @property
    def is_gather(self) -> bool:
        return self.node_type in {"Gather", "Gather Merge"}

    @property
    def has_actuals(self) -> bool:
        return self.actual_rows is not None

    @property
    def loops(self) -> float:
        return float(self.actual_loops) if self.actual_loops is not None else 1.0

    @property
    def total_actual_rows(self) -> float:
        """Total rows produced across all loops (Actual Rows is per-loop average)."""
        if self.actual_rows is None:
            return 0.0
        return float(self.actual_rows) * self.loops

    @property
    def buffer_reads(self) -> int:
        return int(self.shared_read_blocks or 0) + int(self.local_read_blocks or 0) + int(self.temp_read_blocks or 0)

    @property
    def buffer_hits(self) -> int:
        return int(self.shared_hit_blocks or 0) + int(self.local_hit_blocks or 0)

    @property
    def temp_blocks(self) -> int:
        return int(self.temp_read_blocks or 0) + int(self.temp_written_blocks or 0)

    @property
    def row_estimate_error(self) -> Optional[float]:
        """q-error: max(actual/estimated, estimated/actual). 1.0 is perfect."""
        if self.actual_rows is None or self.plan_rows is None:
            return None
        actual = float(self.actual_rows)
        estimate = float(self.plan_rows)
        if actual <= 0 and estimate <= 0:
            return 1.0
        if actual <= 0:
            return estimate if estimate > 0 else 1.0
        if estimate <= 0:
            return actual
        return max(actual / estimate, estimate / actual)

    @property
    def self_time_ms(self) -> Optional[float]:
        """Approximate time spent in this node (total minus children, per loop)."""
        if self.actual_total_time is None:
            return None
        child_time = 0.0
        for child in self.children:
            if child.actual_total_time is not None:
                child_time += float(child.actual_total_time) * child.loops
        own = float(self.actual_total_time) * self.loops - child_time
        return max(own, 0.0)

    def walk(self) -> Iterator["PlanNode"]:
        """Yield this node and all descendants (pre-order)."""
        yield self
        for child in self.children:
            yield from child.walk()

    def display_name(self) -> str:
        parts = [self.node_type]
        if self.relation_name:
            parts.append(f"on {self.relation_name}")
        if self.index_name:
            parts.append(f"using {self.index_name}")
        return " ".join(parts)


PlanNode.model_rebuild()


class PlanIR(BaseModel):
    """Normalised execution plan plus top-level execution metadata."""

    root: PlanNode
    planning_time_ms: Optional[float] = None
    execution_time_ms: Optional[float] = None
    pg_version: Optional[str] = None
    source: Optional[str] = None
    schema_version: Optional[str] = None
    raw: Optional[dict[str, Any]] = None

    def model_post_init(self, __context: Any) -> None:  # noqa: D105
        self.assign_paths()

    # ------------------------------------------------------------------
    # Traversal helpers
    # ------------------------------------------------------------------
    def assign_paths(self) -> None:
        def _assign(node: PlanNode, path: str) -> None:
            node.path = path
            for i, child in enumerate(node.children):
                _assign(child, f"{path}.{i}" if path else str(i))

        _assign(self.root, "")

    def walk(self) -> Iterator[PlanNode]:
        yield from self.root.walk()

    def nodes(self) -> list[PlanNode]:
        return list(self.walk())

    def find_nodes(self, *node_types: str) -> list[PlanNode]:
        wanted = set(node_types)
        return [n for n in self.walk() if n.node_type in wanted]

    def scan_nodes(self) -> list[PlanNode]:
        return [n for n in self.walk() if n.is_scan]

    def node_count(self) -> int:
        return sum(1 for _ in self.walk())

    def max_depth(self) -> int:
        def _depth(node: PlanNode) -> int:
            if not node.children:
                return 1
            return 1 + max(_depth(c) for c in node.children)

        return _depth(self.root)

    # ------------------------------------------------------------------
    # Aggregated metrics
    # ------------------------------------------------------------------
    def buffer_totals(self) -> dict[str, int]:
        totals = {
            "shared_hit": 0,
            "shared_read": 0,
            "shared_dirtied": 0,
            "shared_written": 0,
            "local_hit": 0,
            "local_read": 0,
            "temp_read": 0,
            "temp_written": 0,
        }
        for node in self.walk():
            totals["shared_hit"] += int(node.shared_hit_blocks or 0)
            totals["shared_read"] += int(node.shared_read_blocks or 0)
            totals["shared_dirtied"] += int(node.shared_dirtied_blocks or 0)
            totals["shared_written"] += int(node.shared_written_blocks or 0)
            totals["local_hit"] += int(node.local_hit_blocks or 0)
            totals["local_read"] += int(node.local_read_blocks or 0)
            totals["temp_read"] += int(node.temp_read_blocks or 0)
            totals["temp_written"] += int(node.temp_written_blocks or 0)
        return totals

    def total_rows_returned(self) -> float:
        return self.root.total_actual_rows if self.root.has_actuals else 0.0

    def max_row_estimate_error(self) -> Optional[float]:
        errors = [n.row_estimate_error for n in self.walk() if n.row_estimate_error is not None]
        return max(errors) if errors else None

    # ------------------------------------------------------------------
    # Structural signatures / fingerprints
    # ------------------------------------------------------------------
    def structure_signature(self) -> str:
        """Canonical structural signature: node types, relations, indexes, join strategies."""

        def _sig(node: PlanNode) -> str:
            label = node.node_type
            if node.relation_name:
                label += f":{node.relation_name}"
            if node.index_name:
                label += f"@{node.index_name}"
            if node.join_type:
                label += f"/{node.join_type}"
            if node.children:
                return f"{label}(" + ",".join(_sig(c) for c in node.children) + ")"
            return label

        return _sig(self.root)

    def plan_fingerprint(self) -> str:
        return hashlib.sha256(self.structure_signature().encode("utf-8")).hexdigest()[:16]

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude={"raw"})

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlanIR":
        return cls.model_validate(data)


# ---------------------------------------------------------------------------
# Plan diff models
# ---------------------------------------------------------------------------


class NodeChange(BaseModel):
    """A single difference between two plans."""

    change_type: str  # scan_strategy | join_strategy | added | removed | node_type | buffers | rows | cost
    path: str = ""
    relation: Optional[str] = None
    index_name: Optional[str] = None
    old_node_type: Optional[str] = None
    new_node_type: Optional[str] = None
    old_value: Any = None
    new_value: Any = None
    detail: str = ""


class PlanDiff(BaseModel):
    changed: bool = False
    structure_changed: bool = False
    scan_strategy_changes: list[NodeChange] = Field(default_factory=list)
    join_strategy_changes: list[NodeChange] = Field(default_factory=list)
    node_type_changes: list[NodeChange] = Field(default_factory=list)
    nodes_added: list[NodeChange] = Field(default_factory=list)
    nodes_removed: list[NodeChange] = Field(default_factory=list)
    operator_changes: list[NodeChange] = Field(default_factory=list)
    execution_time_before_ms: Optional[float] = None
    execution_time_after_ms: Optional[float] = None
    execution_time_change_pct: Optional[float] = None
    planning_time_before_ms: Optional[float] = None
    planning_time_after_ms: Optional[float] = None
    total_cost_before: Optional[float] = None
    total_cost_after: Optional[float] = None
    shared_read_before: Optional[int] = None
    shared_read_after: Optional[int] = None
    shared_read_change_pct: Optional[float] = None
    shared_hit_before: Optional[int] = None
    shared_hit_after: Optional[int] = None
    row_estimate_error_before: Optional[float] = None
    row_estimate_error_after: Optional[float] = None
    summary: str = ""
