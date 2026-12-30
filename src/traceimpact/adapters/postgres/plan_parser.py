"""PostgreSQL ``EXPLAIN (FORMAT JSON)`` → :class:`PlanIR` normaliser.

Handles the output shape of PostgreSQL 12 through 19: a JSON array containing
one object with ``Plan``, ``Planning Time`` and ``Execution Time``. Node field
sets vary slightly by version; unknown fields are preserved in ``extra`` so no
information is lost and comparison never depends on raw JSON.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from traceimpact.errors import PlanParseError
from traceimpact.models.plan import PlanIR, PlanNode

# Mapping from PostgreSQL JSON keys to PlanNode fields.
_NODE_FIELD_MAP: dict[str, str] = {
    "Node Type": "node_type",
    "Relation Name": "relation_name",
    "Alias": "alias",
    "Index Name": "index_name",
    "Join Type": "join_type",
    "Parent Relationship": "parent_relationship",
    "CTE Name": "cte_name",
    "Subplan Name": "subplan_name",
    "Function Name": "function_name",
    "Startup Cost": "startup_cost",
    "Total Cost": "total_cost",
    "Plan Rows": "plan_rows",
    "Plan Width": "plan_width",
    "Actual Startup Time": "actual_startup_time",
    "Actual Total Time": "actual_total_time",
    "Actual Rows": "actual_rows",
    "Actual Loops": "actual_loops",
    "Shared Hit Blocks": "shared_hit_blocks",
    "Shared Read Blocks": "shared_read_blocks",
    "Shared Dirtied Blocks": "shared_dirtied_blocks",
    "Shared Written Blocks": "shared_written_blocks",
    "Local Hit Blocks": "local_hit_blocks",
    "Local Read Blocks": "local_read_blocks",
    "Local Dirtied Blocks": "local_dirtied_blocks",
    "Local Written Blocks": "local_written_blocks",
    "Temp Read Blocks": "temp_read_blocks",
    "Temp Written Blocks": "temp_written_blocks",
    "Rows Removed by Filter": "rows_removed_by_filter",
    "Rows Removed by Join Filter": "rows_removed_by_join_filter",
    "Filter": "filter",
    "Index Cond": "index_cond",
    "Join Filter": "join_filter",
    "Hash Cond": "hash_cond",
    "Sort Key": "sort_key",
    "Presorted Key": "presorted_key",
    "Group Key": "group_key",
    "Sort Method": "sort_method",
    "Strategy": "strategy",
    "Partial Mode": "partial_mode",
    "Scan Direction": "scan_direction",
    "Output": "output",
}

# Fields that are part of a node's own definition and are consumed explicitly.
_CONSUMED_KEYS = set(_NODE_FIELD_MAP) | {"Plans"}


def parse_explain_json(
    data: Any,
    *,
    pg_version: Optional[str] = None,
    source: Optional[str] = None,
    schema_version: Optional[str] = None,
) -> PlanIR:
    """Parse raw ``EXPLAIN (FORMAT JSON)`` output into a :class:`PlanIR`.

    ``data`` may be the already-decoded JSON structure, a JSON string, or a
    psycopg2 result value.
    """
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except json.JSONDecodeError as exc:
            raise PlanParseError(f"EXPLAIN output is not valid JSON: {exc}") from exc

    if isinstance(data, dict):
        # Some drivers wrap the array in an object, or a single plan object.
        if "Plan" in data:
            top = data
        elif "EXPLAIN" in data and isinstance(data["EXPLAIN"], list) and data["EXPLAIN"]:
            top = data["EXPLAIN"][0]
        else:
            raise PlanParseError("Unexpected EXPLAIN JSON structure: missing 'Plan'")
    elif isinstance(data, list):
        if not data:
            raise PlanParseError("EXPLAIN JSON output is empty")
        top = data[0]
        if not isinstance(top, dict) or "Plan" not in top:
            raise PlanParseError("EXPLAIN JSON array element does not contain 'Plan'")
    else:
        raise PlanParseError(f"Unexpected EXPLAIN JSON type: {type(data).__name__}")

    plan_dict = top.get("Plan")
    if not isinstance(plan_dict, dict):
        raise PlanParseError("EXPLAIN JSON 'Plan' is not an object")

    root = _parse_node(plan_dict)
    plan = PlanIR(
        root=root,
        planning_time_ms=_float_or_none(top.get("Planning Time")),
        execution_time_ms=_float_or_none(top.get("Execution Time")),
        pg_version=pg_version,
        source=source,
        schema_version=schema_version,
    )
    plan.assign_paths()
    return plan


def _parse_node(data: dict[str, Any]) -> PlanNode:
    node_type = data.get("Node Type")
    if not isinstance(node_type, str) or not node_type:
        raise PlanParseError("Plan node is missing 'Node Type'")

    fields: dict[str, Any] = {"node_type": node_type}

    for pg_key, field_name in _NODE_FIELD_MAP.items():
        if pg_key not in data:
            continue
        value = data[pg_key]
        if field_name in {"startup_cost", "total_cost", "plan_rows"}:
            fields[field_name] = _float_or_zero(value)
        elif field_name == "plan_width":
            fields[field_name] = int(value) if isinstance(value, (int, float)) else 0
        elif field_name in {
            "actual_startup_time",
            "actual_total_time",
            "actual_rows",
            "actual_loops",
            "rows_removed_by_filter",
            "rows_removed_by_join_filter",
        }:
            fields[field_name] = _float_or_none(value)
        elif field_name in {
            "shared_hit_blocks",
            "shared_read_blocks",
            "shared_dirtied_blocks",
            "shared_written_blocks",
            "local_hit_blocks",
            "local_read_blocks",
            "local_dirtied_blocks",
            "local_written_blocks",
            "temp_read_blocks",
            "temp_written_blocks",
        }:
            fields[field_name] = _int_or_none(value)
        elif field_name in {"sort_key", "presorted_key", "group_key", "output"}:
            fields[field_name] = list(value) if isinstance(value, list) else ([value] if value is not None else None)
        else:
            fields[field_name] = value

    # PostgreSQL 17+ may nest buffer metrics under a "Buffers" key in some formats.
    buffers = data.get("Buffers")
    if isinstance(buffers, dict):
        _apply_buffer_aliases(fields, buffers)

    fields["index_cond_present"] = bool(data.get("Index Cond"))

    extra = {k: v for k, v in data.items() if k not in _CONSUMED_KEYS}
    fields["extra"] = extra

    children_raw = data.get("Plans") or []
    children = [_parse_node(child) for child in children_raw if isinstance(child, dict)]
    fields["children"] = children
    return PlanNode(**fields)


def _apply_buffer_aliases(fields: dict[str, Any], buffers: dict[str, Any]) -> None:
    alias_map = {
        "Shared Hit Blocks": "shared_hit_blocks",
        "Shared Read Blocks": "shared_read_blocks",
        "Shared Dirtied Blocks": "shared_dirtied_blocks",
        "Shared Written Blocks": "shared_written_blocks",
        "Local Hit Blocks": "local_hit_blocks",
        "Local Read Blocks": "local_read_blocks",
        "Temp Read Blocks": "temp_read_blocks",
        "Temp Written Blocks": "temp_written_blocks",
    }
    for pg_key, field_name in alias_map.items():
        if pg_key in buffers and fields.get(field_name) is None:
            fields[field_name] = _int_or_none(buffers[pg_key])


def _float_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _float_or_zero(value: Any) -> float:
    result = _float_or_none(value)
    return result if result is not None else 0.0


def _int_or_none(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
