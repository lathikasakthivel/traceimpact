"""Structural comparison of two :class:`PlanIR` execution plans."""

from __future__ import annotations

from collections import Counter

from traceimpact.analysis.statistics import pct_change
from traceimpact.models.plan import NodeChange, PlanDiff, PlanIR, PlanNode

# Scan strategies ordered roughly from cheapest/most selective to least.
_INDEX_LIKE = {"Index Scan", "Index Only Scan", "Bitmap Index Scan", "Bitmap Heap Scan", "Tid Scan", "Tid Range Scan"}


def _scan_relations(plan: PlanIR) -> dict[str, PlanNode]:
    """Pick the primary scan node per relation (the one doing the most work)."""
    result: dict[str, PlanNode] = {}
    for node in plan.scan_nodes():
        if not node.relation_name:
            continue
        key = node.relation_name
        existing = result.get(key)
        if existing is None or _scan_weight(node) > _scan_weight(existing):
            result[key] = node
    return result


def _scan_weight(node: PlanNode) -> float:
    return node.total_actual_rows + node.buffer_reads + node.total_cost


def _node_key(node: PlanNode) -> tuple[str, str, str]:
    return (node.node_type, node.relation_name or "", node.index_name or "")


def diff_plans(before: PlanIR, after: PlanIR) -> PlanDiff:
    """Compare two normalised plans and describe what changed."""
    diff = PlanDiff()

    # ---- top-level metrics -------------------------------------------------
    diff.execution_time_before_ms = before.execution_time_ms
    diff.execution_time_after_ms = after.execution_time_ms
    if before.execution_time_ms is not None and after.execution_time_ms is not None:
        diff.execution_time_change_pct = pct_change(before.execution_time_ms, after.execution_time_ms)

    diff.planning_time_before_ms = before.planning_time_ms
    diff.planning_time_after_ms = after.planning_time_ms
    diff.total_cost_before = before.root.total_cost
    diff.total_cost_after = after.root.total_cost

    before_buf = before.buffer_totals()
    after_buf = after.buffer_totals()
    diff.shared_read_before = before_buf["shared_read"]
    diff.shared_read_after = after_buf["shared_read"]
    if before_buf["shared_read"] or after_buf["shared_read"]:
        diff.shared_read_change_pct = pct_change(before_buf["shared_read"], after_buf["shared_read"])
    diff.shared_hit_before = before_buf["shared_hit"]
    diff.shared_hit_after = after_buf["shared_hit"]

    diff.row_estimate_error_before = before.max_row_estimate_error()
    diff.row_estimate_error_after = after.max_row_estimate_error()

    # ---- structure ---------------------------------------------------------
    diff.structure_changed = before.structure_signature() != after.structure_signature()

    # ---- scan strategy changes per relation -------------------------------
    before_scans = _scan_relations(before)
    after_scans = _scan_relations(after)
    for relation in sorted(set(before_scans) & set(after_scans)):
        old = before_scans[relation]
        new = after_scans[relation]
        if old.node_type != new.node_type:
            diff.scan_strategy_changes.append(
                NodeChange(
                    change_type="scan_strategy",
                    path=new.path,
                    relation=relation,
                    index_name=new.index_name or old.index_name,
                    old_node_type=old.node_type,
                    new_node_type=new.node_type,
                    old_value=old.index_name,
                    new_value=new.index_name,
                    detail=f"Scan on '{relation}' changed from {old.node_type} to {new.node_type}",
                )
            )
        elif old.index_name != new.index_name:
            diff.scan_strategy_changes.append(
                NodeChange(
                    change_type="index_change",
                    path=new.path,
                    relation=relation,
                    index_name=new.index_name,
                    old_node_type=old.node_type,
                    new_node_type=new.node_type,
                    old_value=old.index_name,
                    new_value=new.index_name,
                    detail=f"Index on '{relation}' changed from {old.index_name} to {new.index_name}",
                )
            )

    # ---- join strategy changes --------------------------------------------
    before_joins = [n for n in before.walk() if n.is_join]
    after_joins = [n for n in after.walk() if n.is_join]
    for old, new in zip(before_joins, after_joins):
        if old.node_type != new.node_type:
            diff.join_strategy_changes.append(
                NodeChange(
                    change_type="join_strategy",
                    path=new.path,
                    old_node_type=old.node_type,
                    new_node_type=new.node_type,
                    detail=f"Join strategy changed from {old.node_type} to {new.node_type}",
                )
            )

    # ---- nodes added / removed (by structural key multiset) ---------------
    before_counter = Counter(_node_key(n) for n in before.walk())
    after_counter = Counter(_node_key(n) for n in after.walk())
    for key, count in (after_counter - before_counter).items():
        for _ in range(count):
            diff.nodes_added.append(
                NodeChange(
                    change_type="added",
                    new_node_type=key[0],
                    relation=key[1] or None,
                    index_name=key[2] or None,
                    detail=f"New operator: {key[0]}" + (f" on {key[1]}" if key[1] else ""),
                )
            )
    for key, count in (before_counter - after_counter).items():
        for _ in range(count):
            diff.nodes_removed.append(
                NodeChange(
                    change_type="removed",
                    old_node_type=key[0],
                    relation=key[1] or None,
                    index_name=key[2] or None,
                    detail=f"Removed operator: {key[0]}" + (f" on {key[1]}" if key[1] else ""),
                )
            )

    # ---- per-operator deltas (buffers, time, rows) ------------------------
    diff.operator_changes = _operator_changes(before, after)

    # ---- changed flag & summary -------------------------------------------
    diff.changed = bool(
        diff.structure_changed
        or diff.scan_strategy_changes
        or diff.join_strategy_changes
        or diff.nodes_added
        or diff.nodes_removed
    )
    diff.summary = _build_summary(diff)
    return diff


def _operator_changes(before: PlanIR, after: PlanIR) -> list[NodeChange]:
    """Match operators by relation/type and report large buffer or row deltas."""
    changes: list[NodeChange] = []
    before_by_key: dict[tuple[str, str], PlanNode] = {}
    for node in before.walk():
        if node.relation_name:
            before_by_key[(node.node_type, node.relation_name)] = node
    for node in after.walk():
        if not node.relation_name:
            continue
        old = before_by_key.get((node.node_type, node.relation_name))
        if old is None:
            continue
        old_reads = old.buffer_reads
        new_reads = node.buffer_reads
        if new_reads != old_reads and (new_reads >= 100 or old_reads >= 100):
            changes.append(
                NodeChange(
                    change_type="buffers",
                    path=node.path,
                    relation=node.relation_name,
                    index_name=node.index_name,
                    old_node_type=old.node_type,
                    new_node_type=node.node_type,
                    old_value=old_reads,
                    new_value=new_reads,
                    detail=(
                        f"{node.node_type} on '{node.relation_name}': buffer reads "
                        f"{old_reads} → {new_reads}"
                    ),
                )
            )
        old_err = old.row_estimate_error
        new_err = node.row_estimate_error
        if old_err is not None and new_err is not None and new_err > max(5.0, old_err * 2):
            changes.append(
                NodeChange(
                    change_type="rows",
                    path=node.path,
                    relation=node.relation_name,
                    old_node_type=old.node_type,
                    new_node_type=node.node_type,
                    old_value=round(old_err, 2),
                    new_value=round(new_err, 2),
                    detail=(
                        f"{node.node_type} on '{node.relation_name}': row estimate error "
                        f"{old_err:.1f}x → {new_err:.1f}x"
                    ),
                )
            )
    return changes


def _build_summary(diff: PlanDiff) -> str:
    parts: list[str] = []
    for change in diff.scan_strategy_changes:
        parts.append(change.detail)
    for change in diff.join_strategy_changes:
        parts.append(change.detail)
    if diff.nodes_added:
        parts.append(f"{len(diff.nodes_added)} operator(s) added")
    if diff.nodes_removed:
        parts.append(f"{len(diff.nodes_removed)} operator(s) removed")
    if diff.execution_time_change_pct is not None:
        direction = "increased" if diff.execution_time_change_pct > 0 else "decreased"
        parts.append(f"execution time {direction} {abs(diff.execution_time_change_pct):.1f}%")
    if diff.shared_read_change_pct is not None and diff.shared_read_change_pct not in (0.0,):
        direction = "increased" if diff.shared_read_change_pct > 0 else "decreased"
        parts.append(f"shared buffer reads {direction} {abs(diff.shared_read_change_pct):.1f}%")
    if not parts:
        return "No structural plan changes detected." if not diff.changed else "Plan changed."
    return "; ".join(parts) + "."


def is_worsening_scan_change(change: NodeChange) -> bool:
    """Heuristic: did a scan strategy move from index-based to sequential?"""
    old = change.old_node_type or ""
    new = change.new_node_type or ""
    if new == "Seq Scan" and old in _INDEX_LIKE:
        return True
    return False


def is_improving_scan_change(change: NodeChange) -> bool:
    old = change.old_node_type or ""
    new = change.new_node_type or ""
    if old == "Seq Scan" and new in _INDEX_LIKE:
        return True
    return False
