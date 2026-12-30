"""Write-cost-aware index evaluation.

Adding an index speeds up reads but slows down writes. TraceImpact quantifies the
trade-off in two ways:

* **Empirical write overhead** – when a representative write statement is
  supplied (``--write-sql``), it is executed before and after creating the
  candidate index inside a transaction that is always rolled back.
* **Heuristic estimate** – storage footprint and relative write overhead from
  table/index sizes when no write statement is available.
"""

from __future__ import annotations

from typing import Optional

from traceimpact.models.index import IndexRecommendation


def estimate_storage_mb(table_size_bytes: int, row_count: float, index_columns: int, method: str = "btree") -> Optional[float]:
    """Rough storage estimate for a new index (MB).

    B-tree entries are approximated at ~24 bytes per row plus overhead; GIN
    indexes are typically larger. This is an estimate, clearly labelled as such
    in reports.
    """
    if row_count <= 0:
        return None
    bytes_per_row = 16 + 8 * max(index_columns, 1)
    if method == "gin":
        bytes_per_row *= 4
    elif method == "hash":
        bytes_per_row = 16
    estimated_bytes = row_count * bytes_per_row * 1.3  # fill-factor / page overhead
    return round(estimated_bytes / (1024 * 1024), 3)


def apply_heuristic_write_cost(rec: IndexRecommendation, *, table_size_bytes: int, row_count: float, existing_index_count: int) -> None:
    """Populate storage and qualitative write-overhead fields without executing DML."""
    rec.storage_estimate_mb = estimate_storage_mb(table_size_bytes, row_count, len(rec.columns), rec.method)
    # Each additional index adds maintenance work to every write. The relative
    # overhead shrinks as the number of existing indexes grows.
    overhead = round(100.0 / max(existing_index_count + 1, 1), 1)
    rec.write_overhead_pct = overhead
    rec.tradeoffs.append(
        f"Estimated write overhead ≈ {overhead:.1f}% relative to the current {existing_index_count} index(es) "
        "(heuristic; supply --write-sql for an empirical measurement)."
    )


def summarise_write_cost(before_ms: float, after_ms: float) -> tuple[Optional[float], list[str]]:
    """Return (overhead_pct, tradeoff notes) for an empirical write measurement."""
    notes: list[str] = []
    if before_ms <= 0:
        return None, notes
    overhead = (after_ms - before_ms) / before_ms * 100.0
    notes.append(
        f"Empirical write cost changed from {before_ms:.2f} ms to {after_ms:.2f} ms ({overhead:+.1f}%)."
    )
    if overhead > 50:
        notes.append("Write overhead is high; consider whether the read benefit justifies this index.")
    return round(overhead, 2), notes
