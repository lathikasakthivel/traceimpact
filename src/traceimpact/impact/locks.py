"""PostgreSQL DDL lock / rewrite risk analysis and a contention probe.

Migrations and candidate fixes do not only change plans: they take locks and
sometimes rewrite tables. This module provides:

* :func:`analyze_lock_risks` – a static, dependency-free classifier mapping DDL
  statements to their dominant PostgreSQL lock level, what they block, whether
  they rewrite the table, and a safer alternative;
* :func:`probe_ddl_lock_contention` – an empirical probe (isolated databases
  only) that holds a write lock on the target table in one transaction and
  measures whether the DDL waits for it, using ``lock_timeout``. Everything is
  rolled back; no schema or data changes persist.

The static classifier is intentionally conservative and heuristic about
duration: it does not know table sizes, so callers should treat long/rewrite
flags as risk signals, not measurements. The probe supplies the real signal.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Optional

from traceimpact.models.impact import LockProbeResult, LockRisk
from traceimpact.sql.parser import split_sql_statements

_DYNAMIC_DDL_RE = re.compile(
    r"^\s*(?:CREATE\s+(?:UNIQUE\s+)?INDEX|CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+(?:INDEX|TABLE)|ANALYZE|REINDEX)\b",
    re.IGNORECASE,
)

_VOLATILE_DEFAULT_RE = re.compile(
    r"\b(gen_random_uuid|uuid_generate_v\d|random|clock_timestamp|timeofday|nextval|setval)\s*\(",
    re.IGNORECASE,
)
_LOCK_PROBE_MODES = {"ACCESS EXCLUSIVE", "SHARE", "SHARE ROW EXCLUSIVE", "EXCLUSIVE"}


def _clean(statement: str, limit: int = 400) -> str:
    text = " ".join(statement.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _ident(raw: str) -> Optional[str]:
    raw = raw.strip()
    if not raw:
        return None
    # Strip ONLY / schema qualifiers for the probe table name.
    match = re.match(r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_$]*)(?:\.(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_$]*))?', raw)
    if not match:
        return None
    parts = [p.strip('"') for p in match.group(0).split(".")]
    return parts[-1]


def _table_from(statement: str, pattern: str) -> Optional[str]:
    match = re.search(pattern, statement, re.IGNORECASE)
    if not match:
        return None
    raw = match.group(1)
    return _ident(raw)


def _risk(
    *,
    statement: str,
    operation: str,
    table: Optional[str],
    index: Optional[str] = None,
    lock_mode: str,
    blocks: list[str],
    rewrite: bool = False,
    concurrent: bool = False,
    duration: str = "short",
    risk: str = "low",
    reason: str = "",
    recommendation: str = "",
    file: Optional[str] = None,
    line: Optional[int] = None,
) -> LockRisk:
    return LockRisk(
        statement=_clean(statement),
        operation=operation,
        table=table,
        index=index,
        lock_mode=lock_mode,
        blocks=list(dict.fromkeys(blocks)),
        rewrite=rewrite,
        concurrent=concurrent,
        duration=duration,
        risk=risk,
        reason=reason,
        recommendation=recommendation,
        file=file,
        line=line,
    )


def _classify_index_create(statement: str, **where: Any) -> LockRisk:
    concurrent = bool(re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", statement, re.IGNORECASE))
    table = _table_from(statement, r"\bON\s+(?:ONLY\s+)?((?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)")
    index_match = re.search(
        r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(\"?[A-Za-z_][\w$]*\"?)",
        statement,
        re.IGNORECASE,
    )
    index = index_match.group(1).strip('"') if index_match else None
    if concurrent:
        return _risk(
            statement=statement,
            operation="create_index",
            table=table,
            index=index,
            lock_mode="SHARE UPDATE EXCLUSIVE",
            blocks=["DDL"],
            concurrent=True,
            duration="long",
            risk="medium",
            reason="CREATE INDEX CONCURRENTLY avoids blocking reads/writes but takes longer, cannot run inside "
            "a transaction block, and leaves an INVALID index if it is interrupted.",
            recommendation="Run outside a transaction (e.g. migration framework's non-transactional mode) and "
            "check pg_index.indisvalid afterwards; drop and retry on failure.",
            **where,
        )
    return _risk(
        statement=statement,
        operation="create_index",
        table=table,
        index=index,
        lock_mode="SHARE",
        blocks=["writes"],
        duration="long",
        risk="high",
        reason="CREATE INDEX without CONCURRENTLY holds a SHARE lock on the table for the whole build, blocking "
        "INSERT/UPDATE/DELETE while the index is built in one transaction.",
        recommendation="Use CREATE INDEX CONCURRENTLY (outside a transaction) for existing large tables.",
        **where,
    )


def _classify_index_drop(statement: str, **where: Any) -> LockRisk:
    concurrent = bool(re.search(r"DROP\s+INDEX\s+CONCURRENTLY\b", statement, re.IGNORECASE))
    index_match = re.search(
        r"DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(\"?[A-Za-z_][\w$]*\"?)",
        statement,
        re.IGNORECASE,
    )
    index = index_match.group(1).strip('"') if index_match else None
    if concurrent:
        return _risk(
            statement=statement,
            operation="drop_index",
            table=None,
            index=index,
            lock_mode="SHARE UPDATE EXCLUSIVE",
            blocks=["DDL"],
            concurrent=True,
            duration="medium",
            risk="medium",
            reason="DROP INDEX CONCURRENTLY does not block reads/writes, but cannot run in a transaction and "
            "waits for long-running transactions using the index.",
            recommendation="Run outside a transaction block and allow for waiting on active transactions.",
            **where,
        )
    return _risk(
        statement=statement,
        operation="drop_index",
        table=None,
        index=index,
        lock_mode="ACCESS EXCLUSIVE",
        blocks=["reads", "writes", "DDL"],
        duration="short",
        risk="high",
        reason="DROP INDEX without CONCURRENTLY takes ACCESS EXCLUSIVE on the index/table, briefly blocking "
        "all reads and writes queued behind it.",
        recommendation="Use DROP INDEX CONCURRENTLY (outside a transaction) or set a short lock_timeout with retries.",
        **where,
    )


def _classify_alter_table(statement: str, **where: Any) -> LockRisk:
    masked = re.sub(r"'[^']*'", "''", statement)
    table = _table_from(
        statement,
        r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?((?:\"[^\"]+\"|[A-Za-z_][\w$]*)(?:\.(?:\"[^\"]+\"|[A-Za-z_][\w$]*))?)",
    )
    upper = masked.upper()
    del upper
    rewrites = False
    risk = "low"
    duration = "short"
    lock_mode = "ACCESS EXCLUSIVE"
    blocks = ["reads", "writes", "DDL"]
    reasons: list[str] = []
    recommendations: list[str] = []

    if re.search(r"\b(ALTER|SET\s+DATA\s+TYPE)\b[^,]*\bTYPE\b", masked, re.IGNORECASE) or re.search(
        r"\bALTER\s+COLUMN\s+\S+\s+TYPE\b", masked, re.IGNORECASE
    ):
        rewrites = True
        risk = "critical"
        duration = "long"
        reasons.append(
            "Changing a column type usually rewrites the whole table and its indexes under ACCESS EXCLUSIVE, "
            "blocking all reads/writes for the duration."
        )
        recommendations.append(
            "Prefer an expand/contract migration: add a new column, backfill in batches, then swap; or schedule a "
            "maintenance window and validate with a lock_timeout."
        )
    if re.search(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?", masked, re.IGNORECASE) and re.search(
        r"\bADD\s+(?:COLUMN\s+)?", masked, re.IGNORECASE
    ):
        add_clauses = re.findall(r"\bADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?[^,;]+", masked, re.IGNORECASE)
        for clause in add_clauses:
            if re.search(r"\bDEFAULT\b", clause, re.IGNORECASE) and _VOLATILE_DEFAULT_RE.search(clause):
                rewrites = True
                risk = "critical"
                duration = "long"
                reasons.append(
                    "ADD COLUMN with a volatile DEFAULT forces a table rewrite under ACCESS EXCLUSIVE."
                )
                recommendations.append(
                    "Add the column nullable without a volatile default, then backfill in batches."
                )
            elif re.search(r"\bGENERATED\b.*\bSTORED\b", clause, re.IGNORECASE):
                rewrites = True
                risk = "critical"
                duration = "long"
                reasons.append("ADD COLUMN ... GENERATED ... STORED computes values for every row and rewrites the table.")
                recommendations.append("Add the column, backfill in batches and populate it from the application.")
            elif re.search(r"\bDEFAULT\b", clause, re.IGNORECASE):
                risk = max(risk, "medium", key=_risk_rank)
                reasons.append(
                    "ADD COLUMN with a constant DEFAULT is metadata-only on PostgreSQL 11+, but still needs "
                    "ACCESS EXCLUSIVE briefly."
                )
            else:
                risk = max(risk, "low", key=_risk_rank)
    if re.search(r"\bSET\s+NOT\s+NULL\b", masked, re.IGNORECASE):
        risk = max(risk, "high", key=_risk_rank)
        duration = max(duration, "long", key=_duration_rank)
        reasons.append("SET NOT NULL scans the whole table while holding ACCESS EXCLUSIVE.")
        recommendations.append(
            "Add a CHECK (col IS NOT NULL) NOT VALID constraint, VALIDATE CONSTRAINT (SHARE UPDATE EXCLUSIVE), then "
            "SET NOT NULL."
        )
    if re.search(r"\bADD\s+(?:CONSTRAINT\s+\S+\s+)?(?:FOREIGN\s+KEY|REFERENCES)\b", masked, re.IGNORECASE) or re.search(
        r"\bADD\s+(?:CONSTRAINT\s+\S+\s+)?(?:PRIMARY\s+KEY|UNIQUE)\b", masked, re.IGNORECASE
    ):
        if not re.search(r"\bNOT\s+VALID\b", masked, re.IGNORECASE):
            risk = max(risk, "high", key=_risk_rank)
            duration = max(duration, "medium", key=_duration_rank)
            reasons.append(
                "ADD CONSTRAINT validates existing rows (or builds an index for PRIMARY KEY/UNIQUE) under a strong lock."
            )
            recommendations.append(
                "For CHECK/FOREIGN KEY use NOT VALID then VALIDATE CONSTRAINT; for UNIQUE/PRIMARY KEY build the index "
                "with CREATE UNIQUE INDEX CONCURRENTLY and attach it with USING INDEX."
            )
    if re.search(r"\bADD\s+(?:CONSTRAINT\s+\S+\s+)?CHECK\b", masked, re.IGNORECASE) and re.search(
        r"\bNOT\s+VALID\b", masked, re.IGNORECASE
    ):
        risk = max(risk, "low", key=_risk_rank)
        reasons.append("ADD CHECK ... NOT VALID is metadata-only; validate later with VALIDATE CONSTRAINT.")
    if re.search(r"\bSET\s+(?:UN)?LOGGED\b", masked, re.IGNORECASE):
        rewrites = True
        risk = "high"
        duration = "long"
        reasons.append("SET LOGGED/UNLOGGED rewrites the entire table under ACCESS EXCLUSIVE.")
    if re.search(r"\bVALIDATE\s+CONSTRAINT\b", masked, re.IGNORECASE):
        lock_mode = "SHARE UPDATE EXCLUSIVE"
        blocks = ["DDL"]
        risk = max(risk, "medium", key=_risk_rank)
        duration = max(duration, "medium", key=_duration_rank)
        reasons.append(
            "VALIDATE CONSTRAINT scans the table with SHARE UPDATE EXCLUSIVE; reads/writes continue but DDL waits."
        )
    if re.search(r"\b(DETACH\s+PARTITION|DROP\s+CONSTRAINT|DROP\s+COLUMN|RENAME\b)\b", masked, re.IGNORECASE):
        reasons.append("Metadata-only operation needs ACCESS EXCLUSIVE briefly; queued queries wait behind it.")
        recommendations.append("Set a short lock_timeout and retry so the migration does not queue behind long queries.")

    if not reasons:
        reasons.append("ALTER TABLE takes ACCESS EXCLUSIVE for at least part of the operation.")
    if not recommendations:
        recommendations.append("Set lock_timeout for the migration session so DDL fails fast instead of queuing.")
    if rewrites:
        blocks = ["reads", "writes", "DDL"]
    reason = " ".join(reasons)
    # Escalate risk if the statement combines multiple heavy actions.
    if len([r for r in reasons if "rewrites" in r or "rewrite" in r or "validates" in r or "scans" in r]) >= 2:
        risk = max(risk, "critical", key=_risk_rank)
    return _risk(
        statement=statement,
        operation="alter_table",
        table=table,
        lock_mode=lock_mode,
        blocks=blocks,
        rewrite=rewrites,
        duration=duration,
        risk=risk,
        reason=reason,
        recommendation=" ".join(dict.fromkeys(recommendations)),
        **where,
    )


_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_DURATION_ORDER = {"short": 0, "medium": 1, "long": 2}


def _risk_rank(value: str) -> int:
    return _RISK_ORDER.get(value, 0)


def _duration_rank(value: str) -> int:
    return _DURATION_ORDER.get(value, 0)


def _classify_statement(statement: str, **where: Any) -> Optional[LockRisk]:
    text = statement.strip()
    if not text:
        return None
    head = re.match(r"^(?:--[^\n]*\n\s*)*(/\*.*?\*/\s*)*", text, re.DOTALL)
    if head:
        text = text[head.end() :].strip()
    lowered = text.lower()
    if re.match(r"create\s+(?:unique\s+)?index\b", lowered):
        return _classify_index_create(text, **where)
    if re.match(r"drop\s+index\b", lowered):
        return _classify_index_drop(text, **where)
    if re.match(r"alter\s+table\b", lowered):
        return _classify_alter_table(text, **where)
    if re.match(r"reindex\b", lowered):
        concurrent = "concurrently" in lowered
        target = _table_from(text, r"\bREINDEX\s+(?:\([^)]*\)\s*)?(?:INDEX|TABLE|SCHEMA|DATABASE|SYSTEM)\s+(?:CONCURRENTLY\s+)?(\S+)")
        return _risk(
            statement=text,
            operation="reindex",
            table=target,
            lock_mode="SHARE UPDATE EXCLUSIVE" if concurrent else "ACCESS EXCLUSIVE",
            blocks=["DDL"] if concurrent else ["reads", "writes", "DDL"],
            concurrent=concurrent,
            duration="medium",
            risk="medium" if concurrent else "high",
            reason="Concurrent reindex avoids blocking reads/writes; a plain REINDEX blocks all access to the relation.",
            recommendation="Use REINDEX ... CONCURRENTLY where supported, or schedule a maintenance window.",
            **where,
        )
    if re.match(r"vacuum\s+full\b", lowered) or re.match(r"cluster\b", lowered):
        return _risk(
            statement=text,
            operation="rewrite_table",
            table=_table_from(text, r"\b(?:VACUUM\s+FULL(?:\s+ANALYZE)?|CLUSTER)\s+(?:VERBOSE\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=["reads", "writes", "DDL"],
            rewrite=True,
            duration="long",
            risk="critical",
            reason="VACUUM FULL / CLUSTER rewrites the table while holding ACCESS EXCLUSIVE, blocking all access.",
            recommendation="Avoid in application migrations; use regular VACUUM / pg_repack in a maintenance window.",
            **where,
        )
    if re.match(r"truncate\b", lowered):
        return _risk(
            statement=text,
            operation="truncate",
            table=_table_from(text, r"\bTRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=["reads", "writes", "DDL"],
            duration="short",
            risk="high",
            reason="TRUNCATE takes ACCESS EXCLUSIVE and removes all rows in the listed tables.",
            recommendation="Treat as destructive: confirm data lifecycle requirements and avoid running inside PR checks.",
            **where,
        )
    if re.match(r"drop\s+table\b", lowered):
        return _risk(
            statement=text,
            operation="drop_table",
            table=_table_from(text, r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=["reads", "writes", "DDL"],
            duration="short",
            risk="high",
            reason="DROP TABLE takes ACCESS EXCLUSIVE on the table and is irreversible once committed.",
            recommendation="Confirm no code still references the table and roll out removal after deploys drain.",
            **where,
        )
    if re.match(r"create\s+table\b", lowered):
        return _risk(
            statement=text,
            operation="create_table",
            table=_table_from(text, r"\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=[],
            duration="short",
            risk="low",
            reason="Creating a new table only locks the new relation; existing queries are unaffected unless they reference it.",
            recommendation="No special handling required; add indexes in the same migration for new tables where appropriate.",
            **where,
        )
    if re.match(r"create\s+(?:or\s+replace\s+)?(?:materialized\s+)?view\b", lowered):
        materialized = "materialized" in lowered
        return _risk(
            statement=text,
            operation="create_view",
            table=_table_from(text, r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=[],
            rewrite=materialized and "with no data" not in lowered,
            duration="long" if materialized else "short",
            risk="medium" if materialized else "low",
            reason="Materialized view creation populates data and can be long; plain view creation is metadata-only.",
            recommendation="Consider CREATE MATERIALIZED VIEW ... WITH NO DATA followed by REFRESH CONCURRENTLY (requires a unique index).",
            **where,
        )
    if re.match(r"analyze\b", lowered):
        return _risk(
            statement=text,
            operation="analyze",
            table=_table_from(text, r"\bANALYZE\s+(?:\([^)]*\)\s*)?(\S+)") if not re.match(r"analyze\s*;?$", lowered) else None,
            lock_mode="SHARE UPDATE EXCLUSIVE",
            blocks=["DDL"],
            duration="medium",
            risk="low",
            reason="ANALYZE does not block reads or writes; it only conflicts with DDL and other maintenance.",
            recommendation="Safe to run; useful after bulk data changes to refresh planner statistics.",
            **where,
        )
    if re.match(r"create\s+(?:unique\s+)?(?:constraint\s+)?trigger\b", lowered) or re.match(r"create\s+trigger\b", lowered):
        return _risk(
            statement=text,
            operation="create_trigger",
            table=_table_from(text, r"\bON\s+(\S+)"),
            lock_mode="SHARE ROW EXCLUSIVE",
            blocks=["writes", "DDL"],
            duration="short",
            risk="medium",
            reason="CREATE TRIGGER takes SHARE ROW EXCLUSIVE on the table, conflicting with concurrent writes briefly.",
            recommendation="Set lock_timeout so the migration fails fast rather than queueing writes.",
            **where,
        )
    if re.match(r"create\s+(?:or\s+replace\s+)?function\b", lowered):
        return _risk(
            statement=text,
            operation="create_function",
            table=None,
            lock_mode="ACCESS EXCLUSIVE",
            blocks=[],
            duration="short",
            risk="low",
            reason="Creating a function is metadata-only for the new function; existing queries are unaffected.",
            recommendation="No special handling required.",
            **where,
        )
    if re.match(r"create\s+(?:extension|type|schema|sequence)\b", lowered):
        return _risk(
            statement=text,
            operation="create_object",
            table=None,
            lock_mode="ACCESS EXCLUSIVE",
            blocks=[],
            duration="short",
            risk="low",
            reason="Creating a new schema object is low impact on existing queries.",
            recommendation="No special handling required.",
            **where,
        )
    if re.match(r"comment\s+on\b", lowered):
        return _risk(
            statement=text,
            operation="comment",
            table=None,
            lock_mode="SHARE UPDATE EXCLUSIVE",
            blocks=["DDL"],
            duration="short",
            risk="low",
            reason="COMMENT ON is metadata-only and does not block reads or writes.",
            recommendation="No special handling required.",
            **where,
        )
    if re.match(r"(alter\s+(?:index|type|sequence|view|materialized\s+view|function|schema))\b", lowered):
        return _risk(
            statement=text,
            operation="alter_object",
            table=_table_from(text, r"\bALTER\s+\w+\s+(?:IF\s+EXISTS\s+)?(\S+)"),
            lock_mode="ACCESS EXCLUSIVE",
            blocks=["DDL"],
            duration="short",
            risk="medium",
            reason="ALTER on an existing object takes a strong lock on that object; reads/writes of its table may wait.",
            recommendation="Set lock_timeout for the migration session and run outside peak traffic.",
            **where,
        )
    if re.match(r"execute\b", lowered):
        return _risk(
            statement=text,
            operation="execute",
            table=None,
            lock_mode="depends",
            blocks=[],
            duration="short",
            risk="low",
            reason="EXECUTE is dynamic; the lock profile depends on the resolved statement.",
            recommendation="Resolve the dynamic SQL so TraceImpact can classify it.",
            **where,
        )
    return None


def analyze_lock_risks(
    sql_text: str,
    *,
    file: Optional[str] = None,
    include_dynamic: bool = True,
) -> list[LockRisk]:
    """Classify DDL lock/rewrite risk for every statement in ``sql_text``."""
    risks: list[LockRisk] = []
    if not sql_text or not sql_text.strip():
        return risks
    from traceimpact.impact.dynamic import analyze_dynamic_sql

    extraction = analyze_dynamic_sql(sql_text) if include_dynamic else None
    dynamic_sql = {item.sql.strip().lower() for item in extraction.statements} if extraction else set()
    statements: list[tuple[str, Optional[int]]] = []
    try:
        for stmt in split_sql_statements(sql_text):
            if stmt.sql.strip():
                statements.append((stmt.sql, stmt.start_line))
    except Exception:
        statements = [(sql_text, 1)]
    for sql, line in statements:
        risk = _classify_statement(sql, file=file, line=line)
        if risk is not None:
            risks.append(risk)
    # Include recovered DDL from DO blocks / dynamic EXECUTE, since sqlglot
    # cannot classify the procedural wrapper itself.
    if extraction is not None:
        for item in extraction.statements:
            if item.sql.strip().lower() in {r.statement.lower() for r in risks}:
                continue
            risk = _classify_statement(
                item.sql,
                file=file,
                line=(item.line_offset + 1) if item.line_offset is not None else None,
            )
            if risk is not None:
                if item.conditional:
                    risk.reason += f" Executed conditionally ({item.conditional})."
                risk.recommendation = risk.recommendation or item.note
                risks.append(risk)
    del dynamic_sql
    return risks


# ---------------------------------------------------------------------------
# Empirical contention probe (isolated databases only)
# ---------------------------------------------------------------------------


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def probe_ddl_lock_contention(
    adapter: Any,
    lock_risks: list[LockRisk],
    *,
    lock_timeout_ms: int = 200,
    statement_timeout_ms: int = 2000,
    connect: Optional[Callable[..., Any]] = None,
) -> LockProbeResult:
    """Probe whether DDL blocks behind an open writer transaction.

    A blocker transaction locks each target table in ``ROW EXCLUSIVE`` mode
    (what an INSERT/UPDATE/DELETE holds). The DDL then runs in its own
    transaction with ``lock_timeout`` and ``statement_timeout``; a timeout means
    the DDL would have queued behind the writer (and any later writers behind
    it). Both transactions are rolled back.
    """
    result = LockProbeResult(lock_timeout_ms=lock_timeout_ms)
    dsn = getattr(adapter, "dsn", None)
    if not dsn:
        result.notes.append("DDL lock probe skipped: adapter did not expose a connection string.")
        return result
    candidates = [
        risk
        for risk in lock_risks
        if risk.table
        and risk.lock_mode in _LOCK_PROBE_MODES
        and not risk.concurrent
        and risk.operation not in {"execute", "comment", "create_table", "create_object"}
    ]
    if not candidates:
        result.measured = True
        result.notes.append(
            "No lock-conflicting DDL statements to probe (concurrent or low-lock operations only)."
        )
        return result
    if connect is None:
        try:
            import psycopg2

            connect = psycopg2.connect
        except Exception as exc:  # pragma: no cover - dependency present in practice
            result.notes.append(f"DDL lock probe skipped: psycopg2 unavailable ({exc}).")
            return result

    probed_any = False
    for risk in candidates:
        table = risk.table
        statement = risk.statement
        probe_conn = None
        blocker = None
        try:
            try:
                check = adapter.execute(
                    "SELECT to_regclass(%(name)s) IS NOT NULL", {"name": table}
                )
                exists = bool(check and check[0] and check[0][0])
            except Exception:
                exists = True
            if not exists:
                result.skipped.append(f"{risk.operation} on {table}: table does not exist")
                continue
            blocker = connect(dsn, connect_timeout=5)
            blocker.autocommit = False
            with blocker.cursor() as cur:
                cur.execute(f"LOCK TABLE {_quote_ident(table)} IN ROW EXCLUSIVE MODE")
            probe_conn = connect(dsn, connect_timeout=5)
            probe_conn.autocommit = False
            contended = False
            timed_out = False
            error_text = ""
            elapsed_ms = 0.0
            try:
                with probe_conn.cursor() as cur:
                    cur.execute("SET LOCAL statement_timeout = %s", (int(statement_timeout_ms),))
                    cur.execute("SET LOCAL lock_timeout = %s", (int(lock_timeout_ms),))
                    start = time.perf_counter()
                    cur.execute(statement)
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
            except Exception as exc:
                timed_out = True
                error_text = str(exc).strip().splitlines()[-1] if str(exc).strip() else exc.__class__.__name__
                pgcode = getattr(exc, "pgcode", None)
                if pgcode in {"55P03", "57014"} or "lock timeout" in error_text.lower() or "statement timeout" in error_text.lower():
                    contended = True
                else:
                    result.skipped.append(f"{risk.operation} on {table}: probe error ({error_text})")
                    continue
            finally:
                try:
                    probe_conn.rollback()
                except Exception:
                    pass
            probed_any = True
            label = f"{risk.operation} on {table} ({risk.lock_mode})"
            if contended:
                result.contended.append(
                    f"{label} waited > {lock_timeout_ms}ms behind a concurrent writer"
                    + (f" ({error_text})" if error_text else "")
                )
            else:
                result.not_contended.append(f"{label} completed in {elapsed_ms:.1f}ms without waiting for the writer")
            del timed_out
        except Exception as exc:
            result.notes.append(f"DDL lock probe skipped for {risk.operation} on {table}: {exc}")
        finally:
            for conn in (probe_conn, blocker):
                if conn is not None:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass
    result.measured = probed_any
    result.blocked_writes = bool(result.contended)
    if not result.measured:
        result.notes.append("DDL lock probe did not complete any probes.")
    return result


__all__ = ["analyze_lock_risks", "probe_ddl_lock_contention"]
