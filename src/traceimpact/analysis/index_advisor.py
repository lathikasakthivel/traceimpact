"""Index intelligence: recommendations, redundancy detection, HypoPG testing.

Candidate generation combines:

* predicate/join/order-by/group-by analysis of SQL (SQLGlot AST),
* plan evidence (sequential scans, nested-loop inner scans, expensive sorts),
* existing index introspection (skip candidates already covered),
* heuristic partial indexes for constant predicates and expression indexes for
  ``lower()``/``upper()`` filters,
* optional HypoPG hypothetical-index verification of read benefit.

HypoPG verification uses ``SELECT * FROM hypopg_create_index(...)`` and
non-ANALYZE ``EXPLAIN`` before/after on the same session. Hypothetical indexes
are never physical indexes: they do not consume storage and are always reset.

Write-cost evaluation lives in :mod:`traceimpact.benchmark.write_cost`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Optional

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
from traceimpact.sql.index_ddl import HYPOPG_SUPPORTED_METHODS
from traceimpact.sql.parser import DEFAULT_DIALECT, parse_sql

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass
class _Candidate:
    table: str
    columns: tuple[str, ...]
    method: str = "btree"
    opclass: Optional[str] = None
    expressions: tuple[str, ...] = ()
    predicate: Optional[str] = None
    reasons: list[str] = field(default_factory=list)
    queries: set[str] = field(default_factory=set)
    score: float = 0.0
    scan_rows: float = 0.0
    read_cost_before: Optional[float] = None


def _hypopg_capability(adapter: Optional[DatabaseAdapter]) -> dict[str, Any]:
    """Best-effort HypoPG availability/installation probe for any adapter."""
    state: dict[str, Any] = {
        "available": False,
        "installed": False,
        "version": None,
        "error": None,
    }
    if adapter is None:
        return state
    try:
        status_fn = getattr(adapter, "hypopg_status", None)
        if callable(status_fn):
            status = status_fn() or {}
            installed = bool(status.get("installed"))
            available = bool(status.get("available") or installed)
            state.update(
                available=available,
                installed=installed,
                version=status.get("installed_version") or status.get("default_version"),
            )
            return state
        has_fn = getattr(adapter, "has_hypopg", None)
        if callable(has_fn):
            ok = bool(has_fn())
            state.update(available=ok, installed=ok)
    except Exception as exc:  # pragma: no cover - defensive adapter boundary
        state["error"] = str(exc)
    return state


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

    hypopg_state = _hypopg_capability(adapter) if (adapter is not None and use_hypopg) else None
    candidates: dict[tuple[Any, ...], _Candidate] = {}

    def add_candidate(
        table: str,
        columns: list[str],
        reason: str,
        query_id: str,
        score: float,
        scan_rows: float = 0.0,
        method: str = "btree",
        opclass: Optional[str] = None,
        expressions: Optional[list[str]] = None,
        predicate: Optional[str] = None,
    ) -> None:
        cols = tuple(dict.fromkeys(c for c in columns if c))
        if not table or not cols:
            return
        if not all(_IDENT_RE.match(c) for c in cols) or not _IDENT_RE.match(table):
            return
        expr_tuple = tuple(dict.fromkeys(e.strip() for e in (expressions or []) if e and e.strip()))
        # Expressions are generated from a small whitelist in this module; reject
        # anything else rather than emit arbitrary SQL into index DDL.
        if expr_tuple and not all(_EXPRESSION_RE.match(e) for e in expr_tuple):
            return
        predicate_text = (predicate or "").strip() or None
        key = (
            table.lower(),
            tuple(c.lower() for c in cols),
            method.lower(),
            tuple(e.lower() for e in expr_tuple),
            (predicate_text or "").lower(),
        )
        cand = candidates.get(key)
        if cand is None:
            cand = _Candidate(
                table=table.lower(),
                columns=cols,
                method=method.lower(),
                opclass=opclass,
                expressions=expr_tuple,
                predicate=predicate_text,
            )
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

    query_sql_by_id = {q.id: q.sql for q in queries}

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

        # ---- expression predicates (lower/upper on a column) -------------
        def function_expression(node: Optional[exp.Expression]) -> Optional[tuple[str, str, str]]:
            """Return (table, base_column, expression_sql) for lower(col)/upper(col)."""
            if isinstance(node, (exp.Lower, exp.Upper)) and isinstance(node.this, exp.Column):
                col = node.this
                col_name = (col.name or "").strip('"').lower()
                if not _IDENT_RE.match(col_name):
                    return None
                table = resolve(col.table) if col.table else single_table
                if not table or not _IDENT_RE.match(table):
                    return None
                fn = "lower" if isinstance(node, exp.Lower) else "upper"
                return table, col_name, f"{fn}({col_name})"
            return None

        where_node = tree.args.get("where")
        seen_expression_candidates: set[tuple[str, str]] = set()
        if where_node is not None:
            for node in where_node.walk():
                kind: Optional[str] = None
                candidate_node: Optional[exp.Expression] = None
                if isinstance(node, exp.EQ):
                    for side in (node.left, node.right):
                        info = function_expression(side)
                        if info:
                            candidate_node = side
                            kind = "an equality filter"
                            break
                elif isinstance(node, exp.In):
                    candidate_node = node.this
                    kind = "an IN/equality filter"
                elif isinstance(node, (exp.GT, exp.GTE, exp.LT, exp.LTE)):
                    candidate_node = node.left
                    kind = "a range filter"
                elif isinstance(node, (exp.Like, exp.ILike)):
                    pattern = node.expression
                    value = str(pattern.this) if isinstance(pattern, exp.Literal) else ""
                    if not value.startswith(("%", "_")):
                        candidate_node = node.this
                        kind = "a prefix LIKE filter"
                if candidate_node is None or kind is None:
                    continue
                info = function_expression(candidate_node)
                if not info:
                    continue
                table, base_column, expr_sql = info
                if (table, expr_sql) in seen_expression_candidates:
                    continue
                seen_expression_candidates.add((table, expr_sql))
                note_table(table)
                seq_rows = seq_scan_tables.get(table, 0.0)
                score = 3.5 if seq_rows >= 1000 else 1.8
                if "equality" in kind or "IN/equality" in kind:
                    score += 0.5
                add_candidate(
                    table,
                    [base_column],
                    f"expression '{expr_sql}' is used in {kind}",
                    query.id,
                    score,
                    seq_rows,
                    expressions=[expr_sql],
                )
                expr_map = eq_cols if ("equality" in kind or "IN/equality" in kind) else range_cols
                if base_column not in expr_map.setdefault(table, []):
                    expr_map[table].append(base_column)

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

        # Expression indexes for ORDER BY/GROUP BY on lower()/upper().
        for clause_key, reason_label in (("order", "ORDER BY"), ("group", "GROUP BY")):
            clause = tree.args.get(clause_key)
            if clause is None:
                continue
            for node in clause.walk():
                info = function_expression(node)
                if not info:
                    continue
                table, base_column, expr_sql = info
                if (table, expr_sql) in seen_expression_candidates:
                    continue
                seen_expression_candidates.add((table, expr_sql))
                note_table(table)
                add_candidate(
                    table,
                    [base_column],
                    f"expression '{expr_sql}' is used in {reason_label}",
                    query.id,
                    1.4,
                    seq_scan_tables.get(table, 0.0),
                    expressions=[expr_sql],
                )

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

        # ---- partial indexes for constant (literal) predicates -----------
        literal_predicates: dict[str, list[tuple[str, str]]] = {}
        if where_node is not None:
            for node in where_node.walk():
                if not isinstance(node, exp.EQ):
                    continue
                pairs = [(node.left, node.right), (node.right, node.left)]
                for col_node, literal_node in pairs:
                    if not isinstance(col_node, exp.Column):
                        continue
                    literal_sql = _literal_sql(literal_node)
                    if literal_sql is None:
                        continue
                    col_name = (col_node.name or "").strip('"').lower()
                    if not _IDENT_RE.match(col_name):
                        continue
                    table = resolve(col_node.table) if col_node.table else single_table
                    if not table or not _IDENT_RE.match(table):
                        continue
                    predicate_sql = f"{col_name} = {literal_sql}"
                    existing_preds = literal_predicates.setdefault(table, [])
                    if all(predicate_sql != existing_pred for _, existing_pred in existing_preds) and len(existing_preds) < 2:
                        existing_preds.append((col_name, predicate_sql))
        for table, predicates in literal_predicates.items():
            if not predicates:
                continue
            note_table(table)
            excluded = {col for col, _ in predicates}
            eq = [c for c in _dedupe(eq_cols.get(table, [])) if c not in excluded]
            rng = [c for c in _dedupe(range_cols.get(table, [])) if c not in excluded]
            order = [c for c in _dedupe(order_by_cols.get(table, [])) if c not in excluded]
            cols = []
            for col in [*eq, *rng, *order]:
                if col not in cols:
                    cols.append(col)
            cols = cols[:3]
            if not cols:
                continue
            predicate_sql = " AND ".join(pred for _, pred in predicates)
            seq_rows = seq_scan_tables.get(table, 0.0)
            score = 3.2 if seq_rows >= 1000 else 1.7
            if eq:
                score += 0.4
            add_candidate(
                table,
                cols,
                f"partial index on ({', '.join(cols)}) WHERE {predicate_sql} matches constant filter(s)",
                query.id,
                score,
                seq_rows,
                predicate=predicate_sql,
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
        if _is_covered(
            cand.table,
            cand.columns,
            existing,
            method=cand.method,
            predicate=cand.predicate,
            expressions=cand.expressions,
        ):
            continue
        filtered.append(cand)

    # ---- drop candidates that are a leading prefix of another candidate ---
    def _is_prefix_of_other(cand: _Candidate) -> bool:
        if cand.method != "btree":
            return False
        for other in filtered:
            if other is cand or other.method != "btree" or other.table != cand.table:
                continue
            if (other.predicate or "") != (cand.predicate or ""):
                continue
            if other.expressions != cand.expressions:
                continue
            if len(other.columns) > len(cand.columns) and other.columns[: len(cand.columns)] == cand.columns:
                return True
        return False

    filtered = [c for c in filtered if not _is_prefix_of_other(c)]
    filtered.sort(key=lambda c: c.score, reverse=True)

    recommendations: list[IndexRecommendation] = []
    for cand in filtered[:20]:
        rec = _build_recommendation(
            cand,
            plans,
            existing,
            adapter,
            use_hypopg,
            params_by_query,
            query_sql_by_id=query_sql_by_id,
            hypopg_state=hypopg_state,
        )
        recommendations.append(rec)

    redundant = find_redundant_indexes(existing)
    notes: list[str] = []
    if not existing:
        notes.append("No existing indexes were available for coverage/redundancy analysis.")
    if adapter is not None and use_hypopg:
        state = hypopg_state or _hypopg_capability(adapter)
        verified = [r for r in recommendations if r.hypothetical_tested]
        errored = [r for r in recommendations if r.metadata.get("hypopg_error")]
        skipped = [r for r in recommendations if r.metadata.get("hypopg_skipped_reason")]
        if state.get("installed"):
            version = state.get("version")
            version_note = f" {version}" if version else ""
            if verified:
                notes.append(
                    f"HypoPG{version_note} verified {len(verified)} candidate(s) with hypothetical plans "
                    "(estimated costs only; no physical indexes were created)."
                )
            if errored:
                first = str(errored[0].metadata.get("hypopg_error") or "").splitlines()[0][:240]
                notes.append(
                    f"HypoPG verification failed for {len(errored)} candidate(s); heuristic estimates were kept. "
                    f"First error: {first}"
                )
            if skipped:
                reasons = sorted(
                    {str(r.metadata.get("hypopg_skipped_reason")) for r in skipped if r.metadata.get("hypopg_skipped_reason")}
                )
                notes.append(
                    f"HypoPG verification skipped for {len(skipped)} candidate(s) ({'; '.join(reasons)})."
                )
            if recommendations and not (verified or errored or skipped):
                notes.append(
                    "HypoPG is installed but no candidate could be verified (no captured query SQL/plan variants)."
                )
        elif state.get("available"):
            notes.append(
                "HypoPG is available on the server but is not enabled in this database; read-benefit "
                "estimates are heuristic. Enable it with CREATE EXTENSION hypopg; (TraceImpact enables it "
                "automatically only inside isolated scratch/docker databases)."
            )
        else:
            notes.append(
                "HypoPG is not available/installed; read-benefit estimates are heuristic. "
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


_EXPRESSION_RE = re.compile(r"^(?:lower|upper)\([A-Za-z_][A-Za-z0-9_]*\)$", re.IGNORECASE)


def _literal_sql(node: Optional[exp.Expression]) -> Optional[str]:
    """Return a safe SQL literal for simple constant predicates, else None."""
    if isinstance(node, exp.Literal):
        text = node.sql(dialect="postgres")
        return text if len(text) <= 120 else None
    if isinstance(node, exp.Boolean):
        return "TRUE" if bool(node.this) else "FALSE"
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        return f"-{node.this.sql(dialect='postgres')}"
    return None


def _build_recommendation(
    cand: _Candidate,
    plans: dict[str, PlanIR],
    existing: list[ExistingIndex],
    adapter: Optional[DatabaseAdapter],
    use_hypopg: bool,
    params_by_query: Optional[dict[str, dict]] = None,
    *,
    query_sql_by_id: Optional[dict[str, str]] = None,
    hypopg_state: Optional[dict[str, Any]] = None,
) -> IndexRecommendation:
    cols = list(cand.columns)
    expressions = list(cand.expressions)
    index_name = _index_name(
        cand.table,
        cols,
        cand.method,
        predicate=cand.predicate,
        expressions=expressions,
    )
    if expressions:
        key_sql = ", ".join(expressions)
    else:
        key_sql = ", ".join(f"{c} {cand.opclass}" if cand.opclass else c for c in cols)
    if cand.method == "btree":
        sql = f"CREATE INDEX {index_name} ON {cand.table} ({key_sql})"
    else:
        sql = f"CREATE INDEX {index_name} ON {cand.table} USING {cand.method} ({key_sql})"
    if cand.predicate:
        sql += f" WHERE {cand.predicate}"
    sql += ";"

    benefit = "high" if cand.score >= 3.0 else "medium" if cand.score >= 1.5 else "low"
    confidence = 0.8 if cand.score >= 3.0 else 0.55 if cand.score >= 1.5 else 0.35

    tradeoffs = [
        "Adds write overhead for INSERT/UPDATE/DELETE on the table.",
        "Consumes storage and must be maintained by VACUUM.",
        "Verify the planner uses it with EXPLAIN after creation.",
    ]
    if cand.method == "gin":
        tradeoffs.append("GIN trigram indexes require the pg_trgm extension and slow down writes more than B-trees.")
    if cand.predicate:
        tradeoffs.append(
            "Partial index only covers queries whose predicates match its WHERE clause; verify application queries match."
        )
    if expressions:
        tradeoffs.append(
            "Expression index is only used when queries use the same expression; verify with EXPLAIN."
        )
    rec = IndexRecommendation(
        table=cand.table,
        columns=cols,
        method=cand.method,
        expressions=expressions,
        predicate=cand.predicate,
        reason="; ".join(cand.reasons),
        benefit=benefit,
        confidence=confidence,
        sql=sql,
        related_queries=sorted(cand.queries),
        tradeoffs=tradeoffs,
    )

    # ---- HypoPG verification ----------------------------------------------
    if adapter is None or not use_hypopg:
        return rec
    state = hypopg_state or _hypopg_capability(adapter)
    if not state.get("installed"):
        return rec
    if cand.method.lower() not in HYPOPG_SUPPORTED_METHODS:
        rec.metadata["hypopg_skipped_reason"] = f"unsupported access method '{cand.method}'"
        return rec

    best: Optional[tuple[float, float, float, str]] = None
    errors: list[str] = []
    for query_id in sorted(cand.queries):
        for plan_key, plan in _plans_for_query(plans, query_id):
            # Plans carry their source SQL so HypoPG can re-plan the query.
            sql_text = plan.source or (query_sql_by_id or {}).get(query_id) or (query_sql_by_id or {}).get(plan_key)
            if not sql_text:
                errors.append(f"{plan_key}: no query SQL captured")
                continue
            raw_params = (params_by_query or {}).get(plan_key) or None
            params = (
                {key: value for key, value in raw_params.items() if value is not None}
                if raw_params
                else None
            )
            pair_fn = getattr(adapter, "explain_with_hypothetical_pair", None)
            try:
                if callable(pair_fn):
                    before_plan, after_plan = pair_fn(sql_text, sql, params=params)
                    before_cost = float(before_plan.root.total_cost)
                else:
                    # Backward-compatible fallback for adapters implementing only
                    # the single-plan method: use captured plan cost as baseline.
                    before_cost = float(plan.root.total_cost)
                    after_plan = adapter.explain_with_hypothetical(sql_text, sql, params=params)  # type: ignore[attr-defined]
                after_cost = float(after_plan.root.total_cost)
            except Exception as exc:  # keep heuristics if hypothetical test fails
                errors.append(str(exc).splitlines()[0][:300] if str(exc) else type(exc).__name__)
                continue
            if before_cost <= 0:
                errors.append(f"{plan_key}: non-positive baseline cost")
                continue
            improvement = (before_cost - after_cost) / before_cost * 100.0
            if best is None or improvement > best[0]:
                best = (improvement, before_cost, after_cost, plan_key)

    if errors:
        rec.metadata["hypopg_error"] = errors[0]
        rec.metadata["hypopg_errors"] = errors[:3]
    if best is not None:
        improvement, before_cost, after_cost, plan_key = best
        rec.hypothetical_tested = True
        rec.read_cost_before = before_cost
        rec.read_cost_after = after_cost
        rec.estimated_read_improvement_pct = round(improvement, 2)
        rec.metadata["hypopg_query_id"] = plan_key
        rec.metadata["hypopg_hypothetical_only"] = True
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


def _index_name(
    table: str,
    columns: list[str],
    method: str = "btree",
    *,
    predicate: Optional[str] = None,
    expressions: Optional[list[str]] = None,
) -> str:
    prefix = "idx" if method == "btree" else f"idx_{method}"
    raw = f"{prefix}_{table}_{'_'.join(columns)}"
    raw = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    if predicate or expressions:
        modifier = "partial" if predicate else "expr"
        digest = hashlib.sha1(
            ((predicate or "") + "|" + ",".join(expressions or [])).encode("utf-8")
        ).hexdigest()[:6]
        suffix = f"_{modifier}_{digest}"
        raw = raw[: max(1, 60 - len(suffix))] + suffix
    else:
        if len(raw) > 60:
            raw = raw[:60]
    return raw


def _normalize_sql_fragment(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _is_covered(
    table: str,
    columns: tuple[str, ...],
    existing: list[ExistingIndex],
    method: str = "btree",
    *,
    predicate: Optional[str] = None,
    expressions: tuple[str, ...] = (),
) -> bool:
    cols = tuple(c.lower() for c in columns)
    candidate_predicate = _normalize_sql_fragment(predicate)
    for idx in existing:
        if idx.table.lower() != table.lower():
            continue
        existing_predicate = _normalize_sql_fragment(idx.predicate)
        if candidate_predicate:
            if not existing_predicate or existing_predicate != candidate_predicate:
                continue
        elif existing_predicate:
            # A partial index does not cover an unconditional candidate.
            continue
        if expressions:
            if idx.method.lower() != method.lower():
                continue
            wanted = [_normalize_sql_fragment(e) for e in expressions]
            existing_exprs = [_normalize_sql_fragment(e) for e in idx.expressions]
            if existing_exprs:
                if all(e in existing_exprs for e in wanted):
                    return True
                continue
            definition = _normalize_sql_fragment(idx.definition)
            if all(e in definition for e in wanted):
                return True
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
