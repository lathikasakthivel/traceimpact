"""Index intelligence: recommendations, redundancy detection, HypoPG testing.

Candidate generation combines:

* predicate/join/order-by/group-by analysis of SQL (SQLGlot AST),
* plan evidence (sequential scans, nested-loop inner scans, expensive sorts),
* existing index introspection (skip candidates already covered),
* optional HypoPG hypothetical-index verification of read benefit.

Write-cost evaluation lives in :mod:`traceimpact.benchmark.write_cost`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from sqlglot import exp

from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.models.index import (
    ExistingIndex,
    IndexRecommendation,
    IndexReport,
    RedundantIndex,
)
from traceimpact.models.plan import PlanIR
from traceimpact.models.query import Query
from traceimpact.sql.dependencies import extract_dependencies
from traceimpact.sql.parser import DEFAULT_DIALECT, parse_sql

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class _Candidate:
    table: str
    columns: tuple[str, ...]
    method: str = "btree"
    opclass: Optional[str] = None
    reasons: list[str] = field(default_factory=list)
    queries: set[str] = field(default_factory=set)
    score: float = 0.0
    scan_rows: float = 0.0
    read_cost_before: Optional[float] = None


def recommend_indexes(
    queries: list[Query],
    *,
    plans: Optional[dict[str, PlanIR]] = None,
    existing_indexes: Optional[list[ExistingIndex]] = None,
    adapter: Optional[DatabaseAdapter] = None,
    use_hypopg: bool = True,
    params_by_query: Optional[dict[str, dict]] = None,
) -> IndexReport:
    """Analyse queries and plans and produce index recommendations."""
    plans = plans or {}
    existing = list(existing_indexes or [])
    if adapter is not None and not existing:
        try:
            existing = adapter.list_indexes()
        except Exception:
            existing = []

    candidates: dict[tuple[str, tuple[str, ...], str], _Candidate] = {}

    def add_candidate(
        table: str,
        columns: list[str],
        reason: str,
        query_id: str,
        score: float,
        scan_rows: float = 0.0,
        method: str = "btree",
        opclass: Optional[str] = None,
    ) -> None:
        cols = tuple(dict.fromkeys(c for c in columns if c))
        if not table or not cols:
            return
        if not all(_IDENT_RE.match(c) for c in cols) or not _IDENT_RE.match(table):
            return
        key = (table.lower(), tuple(c.lower() for c in cols), method)
        cand = candidates.get(key)
        if cand is None:
            cand = _Candidate(table=table.lower(), columns=cols, method=method, opclass=opclass)
            candidates[key] = cand
        if reason not in cand.reasons:
            cand.reasons.append(reason)
        cand.queries.add(query_id)
        cand.score = max(cand.score, score)
        cand.scan_rows = max(cand.scan_rows, scan_rows)

    def resolve_table(aliases: dict[str, str], table: Optional[str]) -> Optional[str]:
        if table:
            return aliases.get(table.lower(), table.lower())
        return single_table

    for query in queries:
        plan_variants = _plans_for_query(plans, query.id)
        seq_scan_tables: dict[str, float] = {}
        for _, variant_plan in plan_variants:
            for table, rows in _seq_scan_evidence(variant_plan).items():
                seq_scan_tables[table] = max(seq_scan_tables.get(table, 0.0), rows)
        tree = parse_sql(query.sql, dialect=DEFAULT_DIALECT)
        if tree is None:
            continue
        deps = extract_dependencies(query.id, query.sql)
        single_table = next(iter(deps.tables)) if len(deps.tables) == 1 else None
        aliases = _table_aliases(tree)

        def resolve(table: Optional[str]) -> Optional[str]:
            return resolve_table(aliases, table)

        def qualify(name: str) -> tuple[Optional[str], str]:
            if "." in name:
                t, c = name.split(".", 1)
                return resolve(t), c
            return single_table, name

        # ---- collect predicates per real table ---------------------------
        eq_cols: dict[str, list[str]] = {}
        range_cols: dict[str, list[str]] = {}
        like_cols: dict[str, list[str]] = {}
        table_order: list[str] = []

        def note_table(table: str) -> None:
            if table not in table_order:
                table_order.append(table)

        for raw_table, column, op in extract_predicates(query.sql):
            table = resolve(raw_table)
            if not table:
                continue
            note_table(table)
            seq_rows = seq_scan_tables.get(table, 0.0)
            if op == "like_contains":
                like_cols.setdefault(table, []).append(column)
                add_candidate(
                    table,
                    [column],
                    f"column '{column}' is filtered with a leading-wildcard LIKE (needs pg_trgm)",
                    query.id,
                    3.0 if seq_rows >= 1000 else 1.5,
                    seq_rows,
                    method="gin",
                    opclass="gin_trgm_ops",
                )
            elif op == "like_prefix":
                range_cols.setdefault(table, []).append(column)
                add_candidate(
                    table,
                    [column],
                    f"column '{column}' is used in a prefix LIKE filter",
                    query.id,
                    3.0 if seq_rows >= 1000 else 1.5,
                    seq_rows,
                )
            else:
                bucket = eq_cols if op in {"eq", "in"} else range_cols
                bucket.setdefault(table, []).append(column)
                is_equality = op in {"eq", "in"}
                score = 3.0 if seq_rows >= 1000 else 1.5
                if is_equality:
                    score += 1.0
                reason = f"column '{column}' is used in {'an' if is_equality else 'a'} {'equality' if is_equality else 'range'} filter"
                add_candidate(table, [column], reason, query.id, score, seq_rows)

        # ---- joins -------------------------------------------------------
        join_cols: dict[str, list[str]] = {}
        for ref in deps.joins:
            table, column = qualify(ref)
            if not table:
                continue
            note_table(table)
            join_cols.setdefault(table, []).append(column)
            seq_rows = seq_scan_tables.get(table, 0.0)
            score = 2.5 if seq_rows >= 1000 else 1.2
            add_candidate(
                table,
                [column],
                f"column '{column}' is used as a join key",
                query.id,
                score,
                seq_rows,
            )

        # ---- ORDER BY / GROUP BY ----------------------------------------
        order_by_cols: dict[str, list[str]] = {}
        for ref in deps.order_by:
            table, column = qualify(ref)
            if table and column != "*":
                order_by_cols.setdefault(table, []).append(column)
        group_by_cols: dict[str, list[str]] = {}
        for ref in deps.group_by:
            table, column = qualify(ref)
            if table and column != "*":
                group_by_cols.setdefault(table, []).append(column)

        # ---- composite candidates from equality + range + ordering -------
        for table in table_order:
            if table in like_cols and not (eq_cols.get(table) or range_cols.get(table)):
                continue
            eq = _dedupe(eq_cols.get(table, []))
            rng = _dedupe(range_cols.get(table, []))
            order = [c for c in _dedupe(order_by_cols.get(table, [])) if c not in eq]
            cols: list[str] = []
            for col in [*eq, *rng, *order]:
                if col not in cols:
                    cols.append(col)
            cols = cols[:3]
            if len(cols) < 2:
                continue
            seq_rows = seq_scan_tables.get(table, 0.0)
            score = 3.0 if seq_rows >= 1000 else 1.5
            if eq:
                score += 1.0
            if len(eq) >= 2:
                score += 0.5
            if any(c in order for c in cols):
                score += 0.5
            parts = []
            if eq:
                parts.append("equality filter")
            if rng:
                parts.append("range filter")
            if any(c in order for c in cols):
                parts.append("ordering")
            add_candidate(
                table,
                cols,
                f"composite index on ({', '.join(cols)}) matches {' + '.join(parts)}",
                query.id,
                score,
                seq_rows,
            )

        # ---- standalone ORDER BY / GROUP BY for unfiltered tables --------
        for table, cols in order_by_cols.items():
            if eq_cols.get(table) or range_cols.get(table) or like_cols.get(table) or join_cols.get(table):
                continue
            unique = _dedupe(cols)[:3]
            add_candidate(
                table,
                unique,
                f"column(s) ({', '.join(unique)}) are used in ORDER BY without a filter (supports index-ordered LIMIT)",
                query.id,
                1.0,
            )
        for table, cols in group_by_cols.items():
            if (
                eq_cols.get(table)
                or range_cols.get(table)
                or like_cols.get(table)
                or join_cols.get(table)
                or order_by_cols.get(table)
            ):
                continue
            unique = _dedupe(cols)[:3]
            add_candidate(
                table,
                unique,
                f"column(s) ({', '.join(unique)}) are used in GROUP BY (may enable index-only grouping)",
                query.id,
                0.6,
            )

    # ---- filter out candidates already covered by existing indexes --------
    filtered: list[_Candidate] = []
    for cand in candidates.values():
        if _is_covered(cand.table, cand.columns, existing, method=cand.method):
            continue
        filtered.append(cand)

    # ---- drop candidates that are a leading prefix of another candidate ---
    def _is_prefix_of_other(cand: _Candidate) -> bool:
        if cand.method != "btree":
            return False
        for other in filtered:
            if other is cand or other.method != "btree" or other.table != cand.table:
                continue
            if len(other.columns) > len(cand.columns) and other.columns[: len(cand.columns)] == cand.columns:
                return True
        return False

    filtered = [c for c in filtered if not _is_prefix_of_other(c)]
    filtered.sort(key=lambda c: c.score, reverse=True)

    recommendations: list[IndexRecommendation] = []
    for cand in filtered[:20]:
        rec = _build_recommendation(cand, plans, existing, adapter, use_hypopg, params_by_query)
        recommendations.append(rec)

    redundant = find_redundant_indexes(existing)
    notes: list[str] = []
    if not existing:
        notes.append("No existing indexes were available for coverage/redundancy analysis.")
    if adapter is not None and use_hypopg:
        if adapter.has_hypopg():
            notes.append("HypoPG is installed: candidate indexes were verified with hypothetical plans.")
        else:
            notes.append(
                "HypoPG is not installed; read-benefit estimates are heuristic. "
                "Install HypoPG for exact hypothetical-index verification."
            )
    if not recommendations:
        notes.append("No missing index candidates were identified from the analysed queries.")

    return IndexReport(
        recommendations=recommendations,
        redundant_indexes=redundant,
        existing_indexes=existing,
        notes=notes,
    )


def _build_recommendation(
    cand: _Candidate,
    plans: dict[str, PlanIR],
    existing: list[ExistingIndex],
    adapter: Optional[DatabaseAdapter],
    use_hypopg: bool,
    params_by_query: Optional[dict[str, dict]] = None,
) -> IndexRecommendation:
    cols = list(cand.columns)
    index_name = _index_name(cand.table, cols, cand.method)
    col_sql = ", ".join(f"{c} {cand.opclass}" if cand.opclass else c for c in cols)
    if cand.method == "btree":
        sql = f"CREATE INDEX {index_name} ON {cand.table} ({col_sql});"
    else:
        sql = f"CREATE INDEX {index_name} ON {cand.table} USING {cand.method} ({col_sql});"

    benefit = "high" if cand.score >= 3.0 else "medium" if cand.score >= 1.5 else "low"
    confidence = 0.8 if cand.score >= 3.0 else 0.55 if cand.score >= 1.5 else 0.35

    tradeoffs = [
        "Adds write overhead for INSERT/UPDATE/DELETE on the table.",
        "Consumes storage and must be maintained by VACUUM.",
        "Verify the planner uses it with EXPLAIN after creation.",
    ]
    if cand.method == "gin":
        tradeoffs.append("GIN trigram indexes require the pg_trgm extension and slow down writes more than B-trees.")
    rec = IndexRecommendation(
        table=cand.table,
        columns=cols,
        method=cand.method,
        reason="; ".join(cand.reasons),
        benefit=benefit,
        confidence=confidence,
        sql=sql,
        related_queries=sorted(cand.queries),
        tradeoffs=tradeoffs,
    )

    # ---- HypoPG verification ----------------------------------------------
    if adapter is not None and use_hypopg and cand.method == "btree" and adapter.has_hypopg():
        best: Optional[tuple[float, float, float, str]] = None
        for query_id in sorted(cand.queries):
            for plan_key, plan in _plans_for_query(plans, query_id):
                before_cost = plan.root.total_cost
                if before_cost <= 0:
                    continue
                # Plans carry their source SQL so HypoPG can re-plan the query.
                sql_text = plan.source
                if not sql_text:
                    continue
                params = (params_by_query or {}).get(plan_key) or None
                try:
                    after_plan = adapter.explain_with_hypothetical(sql_text, sql, params=params)
                except Exception as exc:  # keep heuristics if hypothetical test fails
                    rec.metadata["hypopg_error"] = str(exc)
                    continue
                after_cost = after_plan.root.total_cost
                improvement = (before_cost - after_cost) / before_cost * 100.0
                if best is None or improvement > best[0]:
                    best = (improvement, before_cost, after_cost, plan_key)
        if best is not None:
            improvement, before_cost, after_cost, plan_key = best
            rec.hypothetical_tested = True
            rec.read_cost_before = before_cost
            rec.read_cost_after = after_cost
            rec.estimated_read_improvement_pct = round(improvement, 2)
            rec.metadata["hypopg_query_id"] = plan_key
            if improvement > 20:
                rec.confidence = min(0.95, rec.confidence + 0.15)
            elif improvement <= 0:
                rec.confidence = max(0.1, rec.confidence - 0.3)
                rec.benefit = "low"
                rec.tradeoffs.append("HypoPG estimated no read-cost improvement for the analysed query.")

    return rec


def _plans_for_query(plans: dict[str, PlanIR], query_id: str) -> list[tuple[str, PlanIR]]:
    """Return ``(plan_key, plan)`` for a query and all of its parameter-set variants."""
    found: list[tuple[str, PlanIR]] = []
    if query_id in plans:
        found.append((query_id, plans[query_id]))
    prefix = f"{query_id}#"
    for key in sorted(plans):
        if key.startswith(prefix) and plans[key] is not None:
            found.append((key, plans[key]))
    return found


def _table_aliases(tree: exp.Expression) -> dict[str, str]:
    """Map lowercase table aliases (and real names) to real table names."""
    aliases: dict[str, str] = {}
    for table in tree.find_all(exp.Table):
        real = table.name.strip('"').lower()
        if not real:
            continue
        alias = (table.alias or table.name).strip('"').lower()
        aliases[alias] = real
        aliases.setdefault(real, real)
    return aliases


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(i for i in items if i))


def _index_name(table: str, columns: list[str], method: str = "btree") -> str:
    prefix = "idx" if method == "btree" else f"idx_{method}"
    raw = f"{prefix}_{table}_{'_'.join(columns)}"
    raw = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    if len(raw) > 60:
        raw = raw[:60]
    return raw


def _is_covered(
    table: str,
    columns: tuple[str, ...],
    existing: list[ExistingIndex],
    method: str = "btree",
) -> bool:
    cols = tuple(c.lower() for c in columns)
    for idx in existing:
        if idx.table.lower() != table.lower():
            continue
        if idx.predicate:
            continue
        idx_cols = tuple(c.lower() for c in idx.columns)
        if not idx_cols:
            continue
        if method == "btree":
            if idx.method.lower() != "btree":
                continue
            # A B-tree index covers a candidate when the candidate columns are
            # a leading prefix of the index columns.
            if len(idx_cols) >= len(cols) and idx_cols[: len(cols)] == cols:
                return True
        else:
            # GIN/GiST/etc. only cover the exact same column list and method.
            if idx.method.lower() == method.lower() and idx_cols == cols:
                return True
    return False


def find_redundant_indexes(existing: list[ExistingIndex]) -> list[RedundantIndex]:
    """Detect duplicate or prefix-covered indexes."""
    redundant: list[RedundantIndex] = []
    by_table: dict[str, list[ExistingIndex]] = {}
    for idx in existing:
        by_table.setdefault(idx.table.lower(), []).append(idx)

    for table, indexes in by_table.items():
        for i, idx in enumerate(indexes):
            if idx.is_primary or idx.is_unique:
                continue  # uniqueness/primary-key constraints are not redundant
            idx_cols = tuple(c.lower() for c in idx.columns)
            if not idx_cols:
                continue
            for j, other in enumerate(indexes):
                if i == j:
                    continue
                if other.predicate or idx.predicate:
                    continue
                if other.method != idx.method:
                    continue
                other_cols = tuple(c.lower() for c in other.columns)
                if len(other_cols) < len(idx_cols):
                    continue
                if other_cols[: len(idx_cols)] != idx_cols:
                    continue
                # Exact duplicate: keep the earlier/lexicographically smaller name.
                if other_cols == idx_cols and other.name >= idx.name:
                    continue
                reason = (
                    f"Index '{idx.name}' on ({', '.join(idx.columns)}) is a prefix of "
                    f"'{other.name}' on ({', '.join(other.columns)}) and adds no query coverage."
                    if other_cols != idx_cols
                    else f"Index '{idx.name}' duplicates '{other.name}' on the same columns."
                )
                redundant.append(
                    RedundantIndex(
                        redundant=idx.name,
                        covered_by=other.name,
                        table=table,
                        reason=reason,
                    )
                )
                break
    return redundant


# ---------------------------------------------------------------------------
# Predicate extraction
# ---------------------------------------------------------------------------


def extract_predicates(sql: str, dialect: str = DEFAULT_DIALECT) -> list[tuple[Optional[str], str, str]]:
    """Extract ``(table, column, operator)`` predicate tuples from a SQL statement."""
    tree = parse_sql(sql, dialect=dialect)
    if tree is None:
        return []
    where = tree.args.get("where")
    if where is None:
        return []
    predicates: list[tuple[Optional[str], str, str]] = []

    def col_of(node: exp.Expression) -> Optional[tuple[Optional[str], str]]:
        if isinstance(node, exp.Column):
            return (node.table.lower() if node.table else None, node.name.lower())
        return None

    for node in where.walk():
        if isinstance(node, exp.EQ):
            left, right = col_of(node.left), col_of(node.right)
            target = left or right
            if target:
                predicates.append((target[0], target[1], "eq"))
        elif isinstance(node, exp.In):
            target = col_of(node.this)
            if target:
                predicates.append((target[0], target[1], "in"))
        elif isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
            target = col_of(node.left) or col_of(node.right)
            if target:
                predicates.append((target[0], target[1], "range"))
        elif isinstance(node, exp.Between):
            target = col_of(node.this)
            if target:
                predicates.append((target[0], target[1], "range"))
        elif isinstance(node, (exp.Like, exp.ILike)):
            target = col_of(node.this)
            if target:
                pattern = node.expression
                value = str(pattern.this) if isinstance(pattern, exp.Literal) else ""
                op = "like_contains" if value.startswith(("%", "_")) else "like_prefix"
                predicates.append((target[0], target[1], op))
    # Deduplicate preserving order.
    seen: set[tuple[Optional[str], str, str]] = set()
    unique: list[tuple[Optional[str], str, str]] = []
    for p in predicates:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def _seq_scan_evidence(plan: Optional[PlanIR]) -> dict[str, float]:
    evidence: dict[str, float] = {}
    if plan is None:
        return evidence
    for node in plan.scan_nodes():
        if node.is_seq_scan and node.relation_name:
            rows = node.total_actual_rows if node.has_actuals else node.plan_rows
            evidence[node.relation_name.lower()] = max(evidence.get(node.relation_name.lower(), 0.0), rows)
    return evidence
