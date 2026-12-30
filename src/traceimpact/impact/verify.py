"""Counterfactual fix verification against a real database.

``traceimpact verify`` answers: *does this fix actually resolve the regression,
and what does it cost?* The workflow is:

1. prepare an isolated database from migrations + seed data;
2. measure the target queries in the regressed (pre-fix) state;
3. optionally measure write cost and concurrency behaviour before the fix;
4. apply the candidate fix;
5. measure the same queries again (plus optional concurrency probe and
   storage footprint);
6. compare against stored baselines to decide whether the regression is
   resolved and record any write / storage / concurrency trade-offs.

Non-isolated targets are refused unless ``--allow-external`` is passed, and
even then only reversible index/statistics fixes are accepted.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from traceimpact.adapters import create_adapter
from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.analysis.regression import compare_query
from traceimpact.analysis.statistics import latency_stats, pct_change
from traceimpact.benchmark.executor import ExecutorOptions, benchmark_query
from traceimpact.benchmark.isolation import create_isolation
from traceimpact.benchmark.orchestrator import QueryEntry, expand_queries
from traceimpact.benchmark.seeding import apply_migrations, apply_seed, migration_files
from traceimpact.benchmark.write_cost import estimate_storage_mb, summarise_write_cost
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError, IsolationError
from traceimpact.git_utils import collect_git_info
from traceimpact.impact.catalog import migration_sources_from_paths, schema_version
from traceimpact.impact.composition import compose_fix_candidates
from traceimpact.impact.locks import analyze_lock_risks, probe_ddl_lock_contention
from traceimpact.models.benchmark import QueryMetrics
from traceimpact.models.impact import (
    ConcurrencyCostResult,
    FixCandidate,
    LockProbeResult,
    StorageCostResult,
    VerificationQueryResult,
    VerificationResult,
    WriteCostResult,
)
from traceimpact.models.query import Query
from traceimpact.sql.dependencies import SchemaChange, parse_schema_changes
from traceimpact.sql.parser import split_sql_statements

_CREATE_INDEX_RE = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\s+ON\s+([A-Za-z_][A-Za-z0-9_.\"]*)",
    re.IGNORECASE,
)
_SAFE_EXTERNAL_RE = re.compile(r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?INDEX\b|ANALYZE\b)", re.IGNORECASE)


def _fix_statements(fix_sql: str) -> list[str]:
    try:
        return [stmt.sql for stmt in split_sql_statements(fix_sql) if stmt.sql.strip()]
    except Exception:
        return [fix_sql]


def _index_changes(fix_sql: str) -> list[SchemaChange]:
    changes: list[SchemaChange] = []
    for statement in _fix_statements(fix_sql):
        for change in parse_schema_changes(statement):
            if change.operation == "create_index":
                changes.append(change)
    return changes


def _external_allowed(fix_sql: str) -> tuple[bool, list[str]]:
    """External targets only accept reversible index / ANALYZE fixes."""
    statements = _fix_statements(fix_sql)
    if not statements:
        return False, []
    if not all(_SAFE_EXTERNAL_RE.search(stmt) for stmt in statements):
        return False, []
    created: list[str] = []
    for stmt in statements:
        match = _CREATE_INDEX_RE.search(stmt)
        if match:
            created.append(match.group(1))
    return True, created


def _benchmark_entries(
    adapter: DatabaseAdapter,
    entries: list[QueryEntry],
    options: ExecutorOptions,
    adapter_factory: Optional[Callable[[], DatabaseAdapter]],
) -> dict[str, QueryMetrics]:
    results: dict[str, QueryMetrics] = {}
    for entry in entries:
        query = entry.query.model_copy(update={"id": entry.query_id, "name": entry.query_name})
        try:
            metrics = benchmark_query(
                adapter,
                query,
                dict(entry.params),
                options=options,
                adapter_factory=adapter_factory if options.concurrency > 1 else None,
            )
        except Exception as exc:  # pragma: no cover - defensive
            metrics = QueryMetrics(
                query_id=entry.query_id,
                query_fingerprint=entry.query.fingerprint,
                query_name=entry.query_name,
                sql=entry.query.sql,
                normalized_sql=entry.query.normalized_sql,
                params=dict(entry.params),
                error=str(exc),
            )
        results[entry.query_id] = metrics
    return results


def _aggregate_concurrency(metrics: dict[str, QueryMetrics]) -> tuple[Optional[float], Optional[float], Optional[float]]:
    latencies: list[float] = []
    throughputs: list[float] = []
    for item in metrics.values():
        if item.error:
            continue
        latencies.extend(item.latencies_ms)
        if item.throughput_qps:
            throughputs.append(item.throughput_qps)
    if not latencies:
        return None, None, None
    stats = latency_stats(latencies)
    qps = round(sum(throughputs) / len(throughputs), 2) if throughputs else None
    return round(stats.p95_ms, 4), round(stats.mean_ms, 4), qps


def _resolve_baseline(baselines: dict[str, Any], query: Query, metrics: QueryMetrics) -> Optional[Any]:
    # Baselines are keyed by content-addressed baseline id, not query id, and
    # parameter-sweep combinations share a query fingerprint. Match the exact
    # expanded query id first, then the base query id, then the fingerprint.
    for candidate in baselines.values():
        if candidate.query_id == metrics.query_id:
            return candidate
    for candidate in baselines.values():
        if candidate.query_id == query.id:
            return candidate
    fingerprint = metrics.query_fingerprint or query.fingerprint
    for candidate in baselines.values():
        if fingerprint and candidate.query_fingerprint == fingerprint:
            return candidate
    return None


def _filter_target_queries(
    queries: list[Query],
    target_ids: Optional[list[str]],
) -> list[Query]:
    if not target_ids:
        return list(queries)
    normalized = {re.sub(r"#\d+$", "", qid) for qid in target_ids}
    selected = [q for q in queries if q.id in normalized or re.sub(r"#\d+$", "", q.id) in normalized]
    return selected


def verify_fix(
    config: Config,
    queries: list[Query],
    *,
    fix_sql: Optional[str] = None,
    fix_file: Optional[str | Path] = None,
    fix_title: str = "",
    fix_candidate_id: Optional[str] = None,
    fix_candidate_ids: Optional[list[str]] = None,
    impact_id: Optional[str] = None,
    target_query_ids: Optional[list[str]] = None,
    baseline_label: Optional[str] = None,
    dsn_override: Optional[str] = None,
    iterations: Optional[int] = None,
    warmup: Optional[int] = None,
    concurrency: int = 1,
    write_sql: Optional[str] = None,
    write_iterations: int = 5,
    allow_external: bool = False,
    lock_probe: bool = True,
    store: Any = None,
    environment: Optional[str] = None,
    persist: bool = True,
) -> VerificationResult:
    """Evaluate a fix candidate against a real PostgreSQL database."""
    root = Path(config.project_root or Path.cwd())
    migration_file: Optional[str] = None

    selected_ids: list[str] = []
    for cid in [*(fix_candidate_ids or []), fix_candidate_id]:
        if cid and cid not in selected_ids:
            selected_ids.append(cid)
    composition = None
    candidates: list[FixCandidate] = []
    if store is not None:
        for cid in selected_ids:
            candidate = None
            try:
                candidate = store.get_fix_candidate(cid)
            except Exception:
                candidate = None
            if candidate is not None:
                candidates.append(candidate)
            elif len(selected_ids) > 1:
                raise BenchmarkError(
                    f"Fix candidate '{cid}' not found.",
                    hint="Run 'traceimpact impact candidates' to list candidate ids.",
                )

    if len(selected_ids) > 1:
        if len(candidates) != len(selected_ids):
            raise BenchmarkError(
                "Could not resolve all fix candidates for composition.",
                hint="Run 'traceimpact impact candidates' to list candidate ids.",
            )
        composition = compose_fix_candidates(candidates)
        if not composition.compatible:
            conflicts = "; ".join(issue.message for issue in composition.errors())
            raise BenchmarkError(
                f"Fix candidates cannot be composed: {conflicts}",
                hint="Resolve the conflicting statements or verify each candidate separately.",
            )
        fix_sql = fix_sql or composition.combined_sql
        fix_title = fix_title or f"Composed fix ({len(candidates)} candidate(s))"
        if target_query_ids is None:
            targets: list[str] = []
            for candidate in candidates:
                for qid in candidate.target_queries:
                    if qid not in targets:
                        targets.append(qid)
            if targets:
                target_query_ids = targets
        for candidate in candidates:
            if candidate.migration_file:
                migration_file = candidate.migration_file
                break
    elif selected_ids:
        candidate = candidates[0] if candidates else None
        if candidate is not None:
            fix_sql = fix_sql or candidate.sql
            fix_title = fix_title or candidate.title
            migration_file = candidate.migration_file
            if target_query_ids is None and candidate.target_queries:
                target_query_ids = list(candidate.target_queries)
    if store is not None and impact_id and target_query_ids is None:
        record = store.get_impact(impact_id)
        if record is not None:
            target_query_ids = record.affected_query_ids() or None

    if fix_file:
        path = Path(fix_file)
        if not path.is_absolute():
            candidate_path = root / path
            path = candidate_path if candidate_path.exists() else path
        if not path.is_file():
            raise BenchmarkError(f"Fix file not found: {fix_file}")
        fix_sql = path.read_text(encoding="utf-8")
        fix_title = fix_title or f"Fix from {path.name}"
        migration_file = migration_file or _display_path(path, root)
    if not fix_sql or not fix_sql.strip():
        raise BenchmarkError(
            "No fix SQL provided.",
            hint="Pass --candidate <id>, --sql 'CREATE INDEX ...', or --file path/to/fix.sql.",
        )
    fix_sql = fix_sql.strip()
    if not fix_sql.endswith(";"):
        fix_sql += ";"
    fix_title = fix_title or "Ad-hoc fix"

    target_queries = _filter_target_queries(queries, target_query_ids)
    if not target_queries:
        raise BenchmarkError(
            "No queries selected for verification.",
            hint="Check candidate target queries or pass --queries explicitly.",
        )
    if not queries:
        raise BenchmarkError("No configured queries to verify.")

    base_dsn = config.database_url(dsn_override)
    if not base_dsn:
        raise IsolationError(
            "No database URL configured.",
            hint="Set database.url, pass --db, or export TRACEIMPACT_DATABASE_URL.",
        )

    mode = (config.isolation.mode or "none").lower()
    external_created: list[str] = []
    if mode == "none":
        if not allow_external:
            raise IsolationError(
                "Fix verification applies the candidate fix to a database, so it requires isolation.",
                hint="Set isolation.mode to 'scratch' or 'docker', or pass --allow-external for a reversible index/ANALYZE fix on the target.",
            )
        allowed, external_created = _external_allowed(fix_sql)
        if not allowed:
            raise IsolationError(
                "External verification only supports reversible CREATE INDEX or ANALYZE fixes.",
                hint="Use isolation.mode='scratch' or 'docker' for migration files or other DDL.",
            )

    iters = iterations if iterations is not None else config.benchmarks.iterations
    warm = warmup if warmup is not None else config.benchmarks.warmup
    base_opts = ExecutorOptions(
        iterations=iters,
        warmup=warm,
        concurrency=1,
        capture_plan=True,
        capture_buffers=True,
        timeout_ms=config.benchmarks.timeout_ms,
    )
    entries = expand_queries(target_queries, sweep=config.benchmarks.parameter_sweep)
    if not entries:
        raise BenchmarkError("No query parameter combinations to verify.")

    git = collect_git_info(root)
    lock_risks = analyze_lock_risks(fix_sql)
    result = VerificationResult(
        id=uuid.uuid4().hex[:12],
        project=config.project,
        impact_id=impact_id,
        fix_candidate_id=selected_ids[0] if len(selected_ids) == 1 else None,
        fix_candidate_ids=list(selected_ids),
        composition=composition,
        fix_title=fix_title,
        fix_sql=fix_sql,
        migration_file=migration_file,
        environment=environment or config.project,
        isolated=mode != "none",
        isolation_mode=mode if mode != "none" else "none",
        git_commit=git.commit,
        git_branch=git.branch,
        config_hash=config.config_hash(),
        lock_risks=lock_risks,
    )

    # Baselines for resolution decisions.
    baselines: dict[str, Any] = {}
    resolved_label: Optional[str] = None
    if store is not None:
        try:
            label = baseline_label or config.ci.baseline
            baselines, resolved_label = store.resolve_baselines(label)
            # Keep baselines relevant to the selected target queries.
            target_ids = {q.id for q in target_queries}
            target_fps = {q.fingerprint for q in target_queries if q.fingerprint}
            baselines = {
                key: b
                for key, b in baselines.items()
                if re.sub(r"#\d+$", "", b.query_id) in target_ids or b.query_fingerprint in target_fps
            }
        except Exception:
            baselines = {}
    if not baselines:
        result.notes.append(
            "No matching stored baselines were found; resolution is reported as inconclusive and only before/after measurements are available."
        )
    result.baseline_label = resolved_label or baseline_label

    # Schema version bookkeeping (pre-fix migrations vs pre-fix + fix SQL).
    try:
        sources = migration_sources_from_paths(migration_files(config), root)
    except Exception:
        sources = []
    before_schema = schema_version(sources)
    result.schema_version_before = before_schema
    digest = hashlib.sha256((before_schema + "\0" + fix_sql).encode("utf-8")).hexdigest()[:12]
    result.schema_version_after = digest

    index_changes = _index_changes(fix_sql)
    created_index_names = [
        (change.index or _index_name_for(change, fix_sql)).lower()
        for change in index_changes
    ]
    created_index_names = [name for name in created_index_names if name]
    if mode == "none" and external_created:
        created_index_names = [name.lower() for name in external_created]

    def make_adapter(dsn: str) -> DatabaseAdapter:
        return create_adapter(
            dsn,
            adapter=config.database.adapter,
            connect_timeout=config.database.connect_timeout,
            statement_timeout_ms=config.database.statement_timeout_ms,
        )

    state: dict[str, Any] = {
        "before_metrics": {},
        "after_metrics": {},
        "before_concurrency": {},
        "after_concurrency": {},
        "table_stats": {},
        "storage": [],
        "write_cost": WriteCostResult(),
        "concurrency_cost": ConcurrencyCostResult(concurrency=max(1, concurrency)),
        "lock_probe": LockProbeResult(),
        "apply_error": None,
    }

    def run(dsn: str, *, prepare: bool, isolation_mode: str) -> None:
        adapter = make_adapter(dsn)
        adapter.connect()
        created = False
        try:
            if prepare:
                if config.benchmarks.migrations_dir:
                    apply_migrations(adapter, config, log=result.notes)
                if config.benchmarks.seed_script or config.benchmarks.seed_sql:
                    apply_seed(adapter, config, log=result.notes)
            result.isolation_mode = isolation_mode

            # Capture pre-fix table sizes for storage estimates.
            for change in index_changes:
                table = (change.table or "").split(".")[-1]
                if table and table not in state["table_stats"]:
                    try:
                        state["table_stats"][table] = adapter.relation_stats(table)
                    except Exception:
                        pass

            state["before_metrics"] = _benchmark_entries(adapter, entries, base_opts, None)
            if concurrency > 1:
                conc_opts = ExecutorOptions(
                    iterations=iters,
                    warmup=warm,
                    concurrency=concurrency,
                    capture_plan=False,
                    capture_buffers=False,
                    timeout_ms=config.benchmarks.timeout_ms,
                )
                factory = lambda d=dsn: make_adapter(d)  # noqa: E731
                state["before_concurrency"] = _benchmark_entries(adapter, entries, conc_opts, factory)

            # Empirical write cost before applying the fix (transactional, rolled back).
            if write_sql and index_changes:
                index_stmt = _first_create_index_statement(fix_sql)
                if index_stmt:
                    try:
                        before_w, after_w = adapter.measure_write_cost(  # type: ignore[attr-defined]
                            write_sql, index_stmt, iterations=write_iterations
                        )
                        overhead, notes = summarise_write_cost(before_w, after_w)
                        state["write_cost"] = WriteCostResult(
                            measured=True,
                            write_sql=write_sql,
                            before_ms=round(before_w, 3),
                            after_ms=round(after_w, 3),
                            overhead_pct=overhead,
                            notes=notes,
                        )
                    except Exception as exc:
                        state["write_cost"] = WriteCostResult(
                            measured=False,
                            write_sql=write_sql,
                            notes=[f"Write-cost measurement failed: {exc}"],
                        )

            # Probe whether the candidate DDL would wait behind a concurrent
            # writer. Isolated databases only, and before applying the fix so
            # a CREATE INDEX statement is still valid to execute. Everything
            # is rolled back.
            if mode != "none" and lock_probe and lock_risks:
                try:
                    state["lock_probe"] = probe_ddl_lock_contention(adapter, lock_risks)
                except Exception as exc:
                    state["lock_probe"] = LockProbeResult(
                        notes=[f"DDL lock probe failed: {exc}"]
                    )

            # External targets are never mutated destructively. Refuse to run a
            # CREATE INDEX ... IF NOT EXISTS when the index already exists,
            # because cleanup would otherwise drop a pre-existing index.
            if mode == "none" and created_index_names:
                for name in created_index_names:
                    try:
                        rows = adapter.execute(
                            "SELECT to_regclass(%(name)s) IS NOT NULL",
                            {"name": name},
                        )
                    except Exception:
                        rows = []
                    if rows and rows[0][0]:
                        state["apply_error"] = (
                            f"Index '{name}' already exists on the external target; refusing to apply "
                            "and later drop a pre-existing index."
                        )
                        result.notes.append(state["apply_error"])
                        return

            # Apply the fix.
            try:
                adapter.execute_script(fix_sql)
                created = True
            except Exception as exc:
                state["apply_error"] = str(exc)
                result.notes.append(f"Applying fix failed: {exc}")
                return

            state["after_metrics"] = _benchmark_entries(adapter, entries, base_opts, None)
            if concurrency > 1:
                conc_opts = ExecutorOptions(
                    iterations=iters,
                    warmup=warm,
                    concurrency=concurrency,
                    capture_plan=False,
                    capture_buffers=False,
                    timeout_ms=config.benchmarks.timeout_ms,
                )
                factory = lambda d=dsn: make_adapter(d)  # noqa: E731
                state["after_concurrency"] = _benchmark_entries(adapter, entries, conc_opts, factory)

            # Storage footprint of created indexes.
            for change in index_changes:
                index_name = (change.index or "").lower()
                table = (change.table or "").split(".")[-1]
                stats = state["table_stats"].get(table)
                estimate = None
                if stats is not None:
                    using = str((change.details or {}).get("using") or "btree")
                    estimate = estimate_storage_mb(
                        stats.total_size_bytes, stats.estimated_rows, max(len(change.columns), 1), using
                    )
                actual_mb: Optional[float] = None
                if index_name:
                    try:
                        rows = adapter.execute(
                            "SELECT pg_relation_size(%(name)s::regclass)",
                            {"name": index_name},
                        )
                        if rows and rows[0][0] is not None:
                            actual_mb = round(float(rows[0][0]) / (1024 * 1024), 3)
                    except Exception:
                        actual_mb = None
                notes: list[str] = []
                if estimate is not None:
                    notes.append("Estimated from table row count (heuristic).")
                if actual_mb is not None:
                    notes.append("Measured with pg_relation_size after applying the fix.")
                state["storage"].append(
                    StorageCostResult(
                        index_name=index_name or None,
                        table=table or None,
                        estimated_mb=estimate,
                        actual_mb=actual_mb,
                        notes=notes,
                    )
                )
        finally:
            if mode == "none" and created:
                for name in created_index_names:
                    try:
                        adapter.execute(f'DROP INDEX IF EXISTS "{name}"')
                        result.notes.append(f"Dropped test index '{name}' from the external target after verification.")
                    except Exception as exc:
                        result.notes.append(f"Failed to drop test index '{name}': {exc}")
            adapter.close()

    if mode == "none":
        run(base_dsn, prepare=False, isolation_mode="none")
        result.isolated = False
    else:
        provider = create_isolation(config, base_dsn)
        with provider.session() as info:
            result.notes.append(f"Verified in isolated '{info.mode}' environment.")
            run(info.dsn, prepare=True, isolation_mode=info.mode)

    result.write_cost = state["write_cost"]
    result.lock_probe = state["lock_probe"]
    result.storage_costs = list(state["storage"])
    before_conc = state["before_concurrency"]
    after_conc = state["after_concurrency"]
    if concurrency > 1:
        before_p95, _, before_qps = _aggregate_concurrency(before_conc)
        after_p95, _, after_qps = _aggregate_concurrency(after_conc)
        conc = ConcurrencyCostResult(
            concurrency=concurrency,
            measured=bool(before_p95 is not None and after_p95 is not None),
            before_p95_ms=before_p95,
            after_p95_ms=after_p95,
            before_throughput_qps=before_qps,
            after_throughput_qps=after_qps,
        )
        if before_p95 and after_p95 is not None:
            change = pct_change(before_p95, after_p95)
            conc.latency_change_pct = round(change, 2) if change == change else None  # NaN guard
            conc.notes.append(
                f"Concurrency={concurrency} aggregate p95 changed from {before_p95:.2f} ms to {after_p95:.2f} ms ({change:+.1f}%)."
            )
            if change > 20:
                conc.notes.append("The fix increased latency under concurrency.")
        if before_qps and after_qps:
            throughput_change = pct_change(before_qps, after_qps)
            if throughput_change == throughput_change:  # NaN guard
                conc.throughput_change_pct = round(throughput_change, 2)
                conc.throughput_regressed = throughput_change < -20
                conc.notes.append(
                    f"Concurrency={concurrency} throughput changed from {before_qps:.2f} qps to "
                    f"{after_qps:.2f} qps ({throughput_change:+.1f}%)."
                )
                if conc.throughput_regressed:
                    conc.notes.append("Throughput regressed by more than 20% under concurrency.")
        elif not conc.measured:
            conc.notes.append("Concurrency probe did not collect comparable measurements.")
        result.concurrency_cost = conc

    before_metrics: dict[str, QueryMetrics] = state["before_metrics"]
    after_metrics: dict[str, QueryMetrics] = state["after_metrics"]
    if state["apply_error"] is not None:
        result.verdict = "inconclusive"
        result.summary = f"Could not verify '{fix_title}': applying the fix failed."
        result.resolved = False
        if persist and store is not None:
            store.save_verification(result)
        return result

    baseline_available = bool(baselines)
    query_results: list[VerificationQueryResult] = []
    before_regressions: list[str] = []
    residual_regressions: list[str] = []
    introduced_regressions: list[str] = []
    resolved_ids: list[str] = []
    read_improved = False
    worse = False
    direct_improvements = 0

    for entry in entries:
        qid = entry.query_id
        query = entry.query
        before = before_metrics.get(qid)
        after = after_metrics.get(qid)
        if before is None or after is None:
            continue
        baseline = _resolve_baseline(baselines, query, before) if baseline_available else None
        before_finding = None
        after_finding = None
        if baseline is not None:
            before_finding = compare_query(
                baseline, before, thresholds=config.thresholds, regression_config=config.regression
            )
            after_finding = compare_query(
                baseline, after, thresholds=config.thresholds, regression_config=config.regression
            )
        direct_finding = compare_query(
            before, after, thresholds=config.thresholds, regression_config=config.regression
        )

        was_regression = bool(
            before_finding is not None and before_finding.classification in {"regression", "error"}
        )
        is_regression_after = bool(
            after_finding is not None and after_finding.classification in {"regression", "error"}
        )
        resolved_here = bool(was_regression and not is_regression_after and after.error is None)
        introduced_here = bool(
            after_finding is not None
            and not was_regression
            and after_finding.classification == "regression"
        )
        if was_regression:
            before_regressions.append(qid)
        if resolved_here:
            resolved_ids.append(qid)
        if was_regression and is_regression_after:
            residual_regressions.append(qid)
        if introduced_here:
            introduced_regressions.append(qid)
        if (
            before_finding is not None
            and after_finding is not None
            and was_regression
            and is_regression_after
            and after_finding.score > before_finding.score + 10
        ):
            worse = True
        if direct_finding.classification == "improvement":
            direct_improvements += 1
            read_improved = True
        if after_finding is not None and after_finding.classification == "improvement":
            read_improved = True

        displayed = after_finding or direct_finding
        # A residual/introduced regression is explained against the baseline;
        # otherwise the direct pre-fix -> post-fix change explains what the fix
        # did. Mixing the two produced contradictory diagnosis and reasons
        # (for example "improved 80%" next to "regressed 30%").
        if displayed.classification in {"regression", "error"}:
            diagnosis = displayed.diagnosis or direct_finding.diagnosis
        else:
            diagnosis = direct_finding.diagnosis or displayed.diagnosis
        reasons = list(direct_finding.reasons)
        if (
            after_finding is not None
            and after_finding is not direct_finding
            and after_finding.classification in {"regression", "error"}
        ):
            reasons.extend(
                f"compared with baseline: {reason}"
                for reason in after_finding.reasons
                if reason not in direct_finding.reasons
            )
        query_results.append(
            VerificationQueryResult(
                query_id=qid,
                query_name=entry.query_name,
                classification=displayed.classification,
                severity=displayed.severity,
                resolved=resolved_here,
                introduced_regression=introduced_here,
                score=displayed.score,
                confidence=displayed.confidence,
                latency_before_ms=round(before.stats.p95_ms, 4) if before.stats.count else None,
                latency_after_ms=round(after.stats.p95_ms, 4) if after.stats.count else None,
                latency_change_pct=direct_finding.latency_change_pct,
                execution_time_before_ms=before.execution_time_ms,
                execution_time_after_ms=after.execution_time_ms,
                buffer_read_before=before.buffers.total_reads if before.buffers else None,
                buffer_read_after=after.buffers.total_reads if after.buffers else None,
                buffer_read_change_pct=direct_finding.buffer_read_change_pct,
                plan_changed=direct_finding.plan_changed,
                p_value=direct_finding.p_value,
                effect_size=direct_finding.effect_size,
                diagnosis_summary=diagnosis.summary if diagnosis else "",
                diagnosis_root_cause=diagnosis.root_cause if diagnosis else "unknown",
                evidence=list(diagnosis.evidence) if diagnosis else [],
                reasons=reasons,
                error=after.error or before.error,
            )
        )

    result.queries = query_results
    result.residual_regressions = residual_regressions
    result.introduced_regressions = introduced_regressions
    result.read_improved = read_improved

    if baseline_available and before_regressions:
        if introduced_regressions or worse:
            result.verdict = "worse"
            result.resolved = False
        elif resolved_ids and not residual_regressions:
            result.verdict = "resolved"
            result.resolved = True
        elif resolved_ids and residual_regressions:
            result.verdict = "partially_resolved"
            result.resolved = False
        else:
            result.verdict = "not_resolved"
            result.resolved = False
    elif baseline_available and not before_regressions:
        if introduced_regressions:
            result.verdict = "worse"
            result.resolved = False
        else:
            result.verdict = "inconclusive"
            result.resolved = False
            result.notes.append(
                "None of the selected queries were regressions against the baseline before the fix, so resolution is inconclusive."
            )
    else:
        # No baseline: before/after direct comparison only.
        if introduced_regressions or any(
            q.classification in {"regression", "error"} for q in query_results
        ):
            result.verdict = "worse"
            result.resolved = False
        elif direct_improvements > 0:
            result.verdict = "inconclusive"
            result.resolved = False
            result.notes.append(
                "Direct before/after measurements improved, but no stored baseline was available to confirm the regression was resolved."
            )
        else:
            result.verdict = "inconclusive"
            result.resolved = False

    # Trade-offs summary.
    tradeoffs: list[str] = []
    wc = result.write_cost
    if wc.measured:
        if wc.overhead_pct is not None:
            direction = "increased" if wc.overhead_pct > 0 else "decreased"
            tradeoffs.append(
                f"Write cost {direction} {abs(wc.overhead_pct):.1f}% "
                f"({wc.before_ms} ms → {wc.after_ms} ms per write)."
            )
        tradeoffs.extend(wc.notes)
    elif write_sql:
        tradeoffs.extend(wc.notes)
    else:
        tradeoffs.append(
            "Write cost was not measured empirically (pass --write-sql to measure the write overhead of a new index)."
        )
    for storage in result.storage_costs:
        parts: list[str] = []
        if storage.actual_mb is not None:
            parts.append(f"actual size {storage.actual_mb:.3f} MB")
        if storage.estimated_mb is not None:
            parts.append(f"estimated {storage.estimated_mb:.3f} MB")
        if parts:
            tradeoffs.append(
                f"Index '{storage.index_name or '?'}' on '{storage.table or '?'}' storage: " + ", ".join(parts) + "."
            )
    if result.concurrency_cost.measured:
        tradeoffs.extend(result.concurrency_cost.notes)
    elif concurrency > 1:
        tradeoffs.extend(result.concurrency_cost.notes or ["Concurrency cost was not measured."])
    else:
        tradeoffs.append("Concurrency cost was not probed (pass --concurrency N to test concurrent load).")
    for risk in result.lock_risks:
        if risk.risk in {"high", "critical"}:
            blocks = ", ".join(risk.blocks) or "DDL"
            tradeoffs.append(
                f"Lock risk ({risk.risk}) for {risk.operation} on '{risk.table or '?'}': "
                f"{risk.lock_mode} blocks {blocks}."
                + (f" {risk.recommendation}" if risk.recommendation else "")
            )
    if result.lock_probe.measured:
        for item in result.lock_probe.contended:
            tradeoffs.append(f"Lock probe: {item}.")
        for note in result.lock_probe.notes:
            tradeoffs.append(note)
    elif result.lock_probe.notes:
        tradeoffs.extend(result.lock_probe.notes)
    elif mode == "none":
        tradeoffs.append("DDL lock contention probe was skipped on the external target.")
    result.tradeoffs = list(dict.fromkeys(tradeoffs))

    counts = {
        "queries": len(query_results),
        "resolved": len(resolved_ids),
        "residual": len(residual_regressions),
        "introduced": len(introduced_regressions),
        "read_improved": sum(1 for q in query_results if q.classification == "improvement"),
    }
    result.metadata["counts"] = counts
    result.metadata["before_regressions"] = before_regressions

    if result.verdict == "resolved":
        result.summary = (
            f"Fix '{fix_title}' resolved {len(resolved_ids)} regression(s)"
            + (f" with {len(result.introduced_regressions)} introduced regression(s)" if result.introduced_regressions else "")
            + "."
        )
    elif result.verdict == "partially_resolved":
        result.summary = (
            f"Fix '{fix_title}' resolved {len(resolved_ids)} of {len(before_regressions)} regression(s); "
            f"{len(residual_regressions)} remain."
        )
    elif result.verdict == "not_resolved":
        result.summary = (
            f"Fix '{fix_title}' did not resolve the regression(s): {len(residual_regressions)} still regressed."
        )
    elif result.verdict == "worse":
        result.summary = (
            f"Fix '{fix_title}' made performance worse"
            + (f" ({len(introduced_regressions)} introduced regression(s))" if introduced_regressions else "")
            + "."
        )
    else:
        result.summary = f"Verification of '{fix_title}' was inconclusive."

    if persist and store is not None:
        store.save_verification(result)
    return result


def _index_name_for(change: SchemaChange, fix_sql: str) -> str:
    match = _CREATE_INDEX_RE.search(fix_sql)
    if match:
        return match.group(1)
    return f"idx_{change.table}_{'_'.join(sorted(change.columns))}"


def _first_create_index_statement(fix_sql: str) -> Optional[str]:
    for statement in _fix_statements(fix_sql):
        if re.match(r"^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\b", statement, re.IGNORECASE):
            return statement
    return None


def _display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return path.as_posix()


__all__ = ["verify_fix"]
