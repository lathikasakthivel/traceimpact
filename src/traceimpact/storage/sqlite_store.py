"""SQLite metadata store (local-first, zero-config).

Stores baselines (with label registry), benchmark runs, comparison reports and
report metadata in ``.traceimpact/traceimpact.db``. The store is intentionally
behind a small interface so a PostgreSQL-backed store can be added for team
deployments later.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from traceimpact.errors import StorageError
from traceimpact.models.baseline import Baseline, BaselineSummary
from traceimpact.models.benchmark import BenchmarkRun
from traceimpact.models.impact import (
    FixCandidate,
    ImpactRecord,
    VerificationResult,
)
from traceimpact.models.regression import ComparisonReport
from traceimpact.models.runtime import RuntimeAnalysis, RuntimeCapture
from traceimpact.storage.ids import baseline_from_metrics, compute_baseline_id

SCHEMA = """
CREATE TABLE IF NOT EXISTS baselines (
    id TEXT PRIMARY KEY,
    label TEXT,
    query_fingerprint TEXT NOT NULL,
    query_id TEXT NOT NULL,
    query_name TEXT,
    sql TEXT NOT NULL,
    normalized_sql TEXT,
    environment TEXT,
    git_commit TEXT,
    git_branch TEXT,
    schema_version TEXT,
    config_hash TEXT,
    dataset_size INTEGER,
    concurrency INTEGER,
    plan_fingerprint TEXT,
    p95_ms REAL,
    execution_time_ms REAL,
    created_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_baselines_fingerprint ON baselines(query_fingerprint);
CREATE INDEX IF NOT EXISTS idx_baselines_query_id ON baselines(query_id);
CREATE INDEX IF NOT EXISTS idx_baselines_label ON baselines(label);

CREATE TABLE IF NOT EXISTS baseline_labels (
    label TEXT NOT NULL,
    baseline_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (label, baseline_id)
);
CREATE INDEX IF NOT EXISTS idx_labels_baseline ON baseline_labels(baseline_id);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT,
    environment TEXT,
    git_commit TEXT,
    git_branch TEXT,
    config_hash TEXT,
    dataset_size INTEGER,
    duration_ms REAL,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comparisons (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    baseline_label TEXT,
    environment TEXT,
    verdict TEXT,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    kind TEXT,
    format TEXT,
    path TEXT,
    metadata TEXT
);

CREATE TABLE IF NOT EXISTS impacts (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    project TEXT,
    environment TEXT,
    git_commit TEXT,
    git_branch TEXT,
    base_ref TEXT,
    head_ref TEXT,
    schema_version TEXT,
    previous_schema_version TEXT,
    affected_count INTEGER,
    summary TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_impacts_schema_version ON impacts(schema_version);
CREATE INDEX IF NOT EXISTS idx_impacts_created_at ON impacts(created_at);

CREATE TABLE IF NOT EXISTS fix_candidates (
    id TEXT PRIMARY KEY,
    impact_id TEXT,
    kind TEXT,
    title TEXT,
    status TEXT,
    target_queries TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fix_candidates_impact ON fix_candidates(impact_id);

CREATE TABLE IF NOT EXISTS verifications (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    project TEXT,
    impact_id TEXT,
    fix_candidate_id TEXT,
    verdict TEXT,
    resolved INTEGER,
    environment TEXT,
    isolation_mode TEXT,
    git_commit TEXT,
    schema_version_before TEXT,
    schema_version_after TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verifications_impact ON verifications(impact_id);
CREATE INDEX IF NOT EXISTS idx_verifications_created_at ON verifications(created_at);

CREATE TABLE IF NOT EXISTS runtime_captures (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    label TEXT,
    service TEXT,
    environment TEXT,
    git_commit TEXT,
    git_branch TEXT,
    request_count INTEGER,
    query_count INTEGER,
    nplusone_findings INTEGER,
    sample_rate REAL,
    data TEXT NOT NULL,
    analysis TEXT
);
CREATE INDEX IF NOT EXISTS idx_runtime_captures_label ON runtime_captures(label);
CREATE INDEX IF NOT EXISTS idx_runtime_captures_created_at ON runtime_captures(created_at);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SQLiteStore:
    """SQLite-backed metadata store."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(SCHEMA)
            self._conn.commit()
        except (sqlite3.Error, OSError) as exc:
            raise StorageError(
                f"Could not open metadata store at {self.path}: {exc}",
                hint="Check that the directory is writable or set metadata.path in traceimpact.yml.",
            ) from exc

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "SQLiteStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Cursor]:
        try:
            cur = self._conn.cursor()
            yield cur
            self._conn.commit()
        except sqlite3.Error as exc:
            self._conn.rollback()
            raise StorageError(f"Metadata store error: {exc}") from exc
        finally:
            try:
                cur.close()
            except Exception:
                pass

    # -- baselines ---------------------------------------------------------
    def save_baseline(self, baseline: Baseline, *, label: Optional[str] = None) -> Baseline:
        """Insert or update a baseline. If ``label`` is given, tag it with that label."""
        payload = baseline.model_dump(mode="json")
        effective_label = label or baseline.label
        with self._tx() as cur:
            cur.execute(
                """
                INSERT INTO baselines (
                    id, label, query_fingerprint, query_id, query_name, sql, normalized_sql,
                    environment, git_commit, git_branch, schema_version, config_hash,
                    dataset_size, concurrency, plan_fingerprint, p95_ms, execution_time_ms, created_at, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    label = COALESCE(excluded.label, baselines.label),
                    query_name = excluded.query_name,
                    data = excluded.data,
                    p95_ms = excluded.p95_ms,
                    execution_time_ms = excluded.execution_time_ms
                """,
                (
                    baseline.id,
                    effective_label,
                    baseline.query_fingerprint,
                    baseline.query_id,
                    baseline.query_name,
                    baseline.sql,
                    baseline.normalized_sql,
                    baseline.environment,
                    baseline.git_commit,
                    baseline.git_branch,
                    baseline.schema_version,
                    baseline.config_hash,
                    baseline.dataset_size,
                    baseline.concurrency,
                    baseline.plan_fingerprint,
                    baseline.stats.p95_ms,
                    baseline.execution_time_ms,
                    baseline.created_at.isoformat(),
                    json.dumps(payload),
                ),
            )
            if effective_label:
                cur.execute(
                    "INSERT OR REPLACE INTO baseline_labels (label, baseline_id, created_at) VALUES (?, ?, ?)",
                    (effective_label, baseline.id, _now()),
                )
        if effective_label:
            baseline.label = effective_label
        return baseline

    def save_baselines(
        self,
        baselines: list[Baseline],
        *,
        label: Optional[str] = None,
        replace_label: bool = True,
    ) -> list[Baseline]:
        """Save a batch of baselines, optionally rebinding ``label`` to this batch.

        When ``replace_label`` is true the label is moved to the new baselines
        (old baselines remain stored and addressable by id).
        """
        saved = [self.save_baseline(b, label=None) for b in baselines]
        if label:
            with self._tx() as cur:
                if replace_label:
                    cur.execute("DELETE FROM baseline_labels WHERE label = ?", (label,))
                for b in saved:
                    cur.execute(
                        "INSERT OR REPLACE INTO baseline_labels (label, baseline_id, created_at) VALUES (?, ?, ?)",
                        (label, b.id, _now()),
                    )
                cur.execute("UPDATE baselines SET label = ? WHERE id IN (%s)" % ",".join("?" * len(saved)), [label, *[b.id for b in saved]])
            for b in saved:
                b.label = label
        return saved

    def save_run_as_baselines(
        self,
        run: BenchmarkRun,
        *,
        label: Optional[str] = None,
        replace_label: bool = True,
        only_successful: bool = True,
    ) -> list[Baseline]:
        """Create baselines from every successful query in a benchmark run."""
        baselines: list[Baseline] = []
        for metrics in run.queries:
            if only_successful and not metrics.success():
                continue
            baselines.append(baseline_from_metrics(metrics, run))
        return self.save_baselines(baselines, label=label, replace_label=replace_label)

    def get_baseline(self, baseline_id: str) -> Optional[Baseline]:
        row = self._conn.execute("SELECT data FROM baselines WHERE id = ?", (baseline_id,)).fetchone()
        if row is None:
            return None
        return Baseline.model_validate(json.loads(row["data"]))

    def get_baselines(self, ids: list[str]) -> list[Baseline]:
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self._conn.execute(f"SELECT data FROM baselines WHERE id IN ({placeholders})", ids).fetchall()
        return [Baseline.model_validate(json.loads(r["data"])) for r in rows]

    def list_baselines(
        self,
        *,
        label: Optional[str] = None,
        query_fingerprint: Optional[str] = None,
        environment: Optional[str] = None,
        limit: int = 200,
    ) -> list[BaselineSummary]:
        sql = """
            SELECT b.id, b.label, b.query_fingerprint, b.query_name, b.environment, b.git_branch,
                   b.git_commit, b.schema_version, b.p95_ms, b.created_at
            FROM baselines b
        """
        joins: list[str] = []
        params: list[Any] = []
        if label:
            joins.append("JOIN baseline_labels l ON l.baseline_id = b.id")
        where: list[str] = []
        if label:
            where.append("l.label = ?")
            params.append(label)
        if query_fingerprint:
            where.append("b.query_fingerprint = ?")
            params.append(query_fingerprint)
        if environment:
            where.append("b.environment = ?")
            params.append(environment)
        sql += " " + " ".join(joins)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY b.created_at DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [
            BaselineSummary(
                id=r["id"],
                label=r["label"],
                query_fingerprint=r["query_fingerprint"],
                query_name=r["query_name"],
                environment=r["environment"] or "local",
                git_branch=r["git_branch"],
                git_commit=r["git_commit"],
                schema_version=r["schema_version"],
                p95_ms=r["p95_ms"] or 0.0,
                created_at=_parse_dt(r["created_at"]),
            )
            for r in rows
        ]

    def labels(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT label, COUNT(*) AS n FROM baseline_labels GROUP BY label ORDER BY label"
        ).fetchall()
        return {r["label"]: int(r["n"]) for r in rows}

    def resolve_baselines(self, ref: Optional[str] = None) -> tuple[dict[str, Baseline], Optional[str]]:
        """Resolve a baseline reference to a mapping ``query_id -> Baseline``.

        ``ref`` may be:

        * ``None`` or ``"latest"`` – the most recent baseline per query;
        * a label (e.g. ``"main"``) – latest baseline tagged with that label;
        * a baseline id – that single baseline.

        Returns ``(baselines_by_query_id, label_or_none)``.
        """
        if ref and ref != "latest":
            # Label?
            label_rows = self._conn.execute(
                """
                SELECT b.data FROM baseline_labels l
                JOIN baselines b ON b.id = l.baseline_id
                WHERE l.label = ?
                ORDER BY b.created_at ASC
                """,
                (ref,),
            ).fetchall()
            if label_rows:
                result: dict[str, Baseline] = {}
                for row in label_rows:
                    b = Baseline.model_validate(json.loads(row["data"]))
                    result[b.query_id] = b  # later created_at wins
                return result, ref
            # Single baseline id?
            single = self.get_baseline(ref)
            if single is not None:
                return {single.query_id: single}, single.label or single.id
            raise StorageError(
                f"No baseline or label named '{ref}' found.",
                hint="Run 'traceimpact baseline list' to see available baselines and labels.",
            )

        rows = self._conn.execute("SELECT data FROM baselines ORDER BY created_at ASC").fetchall()
        if not rows:
            return {}, None
        latest: dict[str, Baseline] = {}
        for row in rows:
            b = Baseline.model_validate(json.loads(row["data"]))
            latest[b.query_id] = b
        return latest, "latest"

    def delete_baseline(self, baseline_id: str) -> bool:
        with self._tx() as cur:
            cur.execute("DELETE FROM baseline_labels WHERE baseline_id = ?", (baseline_id,))
            cur.execute("DELETE FROM baselines WHERE id = ?", (baseline_id,))
            return cur.rowcount > 0

    def delete_label(self, label: str) -> int:
        with self._tx() as cur:
            cur.execute("DELETE FROM baseline_labels WHERE label = ?", (label,))
            cur.execute("UPDATE baselines SET label = NULL WHERE label = ?", (label,))
            return cur.rowcount

    def export_baselines(self, *, label: Optional[str] = None) -> list[dict[str, Any]]:
        if label:
            rows = self._conn.execute(
                "SELECT b.data FROM baseline_labels l JOIN baselines b ON b.id = l.baseline_id WHERE l.label = ? ORDER BY b.created_at",
                (label,),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT data FROM baselines ORDER BY created_at").fetchall()
        exported = []
        for row in rows:
            data = json.loads(row["data"])
            exported.append(data)
        return exported

    def import_baselines(self, data: list[dict[str, Any]], *, label: Optional[str] = None, replace_label: bool = False) -> int:
        baselines: list[Baseline] = []
        for item in data:
            try:
                baselines.append(Baseline.model_validate(item))
            except Exception as exc:
                raise StorageError(f"Invalid baseline in import file: {exc}") from exc
        if not baselines:
            return 0
        if label:
            self.save_baselines(baselines, label=label, replace_label=replace_label)
        else:
            for b in baselines:
                self.save_baseline(b)
        return len(baselines)

    # -- runs --------------------------------------------------------------
    def save_run(self, run: BenchmarkRun) -> str:
        payload = run.model_dump(mode="json")
        with self._tx() as cur:
            cur.execute(
                """
                INSERT OR REPLACE INTO runs (id, created_at, kind, environment, git_commit, git_branch, config_hash, dataset_size, duration_ms, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.id,
                    run.created_at.isoformat(),
                    run.kind,
                    run.environment,
                    run.git_commit,
                    run.git_branch,
                    run.config_hash,
                    run.dataset_size,
                    run.duration_ms,
                    json.dumps(payload),
                ),
            )
        return run.id

    def get_run(self, run_id: str) -> Optional[BenchmarkRun]:
        row = self._conn.execute("SELECT data FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        return BenchmarkRun.model_validate(json.loads(row["data"]))

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, created_at, kind, environment, git_commit, git_branch, dataset_size, duration_ms FROM runs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- comparisons -------------------------------------------------------
    def save_comparison(self, report: ComparisonReport) -> str:
        with self._tx() as cur:
            cur.execute(
                "INSERT OR REPLACE INTO comparisons (id, created_at, baseline_label, environment, verdict, data) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    report.id,
                    report.created_at or _now(),
                    report.baseline_label,
                    report.environment,
                    report.verdict,
                    report.model_dump_json(),
                ),
            )
        return report.id

    def get_comparison(self, comparison_id: str) -> Optional[ComparisonReport]:
        row = self._conn.execute("SELECT data FROM comparisons WHERE id = ?", (comparison_id,)).fetchone()
        if row is None:
            return None
        return ComparisonReport.model_validate(json.loads(row["data"]))

    def list_comparisons(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, created_at, baseline_label, environment, verdict FROM comparisons ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- reports -----------------------------------------------------------
    def save_report(self, *, kind: str, format: str, path: str, metadata: Optional[dict[str, Any]] = None) -> str:
        report_id = uuid.uuid4().hex[:12]
        with self._tx() as cur:
            cur.execute(
                "INSERT INTO reports (id, created_at, kind, format, path, metadata) VALUES (?, ?, ?, ?, ?, ?)",
                (report_id, _now(), kind, format, path, json.dumps(metadata or {})),
            )
        return report_id

    def list_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT id, created_at, kind, format, path FROM reports ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

    # -- change impact & verification -------------------------------------
    def save_impact(self, record: ImpactRecord) -> ImpactRecord:
        """Persist an impact analysis (and its fix candidates).

        Impact records are append-only per change set/schema version: the same
        schema version and query set yields a stable record id when supplied,
        otherwise a fresh id is generated. Re-saving the same id updates it.
        """
        if not record.id:
            record.id = uuid.uuid4().hex[:12]
        created = record.created_at.isoformat()
        affected_count = len(record.affected_queries)
        with self._tx() as cur:
            now = _now()
            for index, candidate in enumerate(record.fix_candidates):
                if not candidate.id:
                    candidate.id = f"{record.id}-fix{index + 1}"
                existing = cur.execute(
                    "SELECT status, data FROM fix_candidates WHERE id = ?", (candidate.id,)
                ).fetchone()
                if existing is not None:
                    try:
                        previous = FixCandidate.model_validate(json.loads(existing["data"]))
                    except Exception:
                        previous = None
                    if previous is not None and previous.status != "proposed":
                        # Re-analysing the same change set must not forget that a
                        # candidate has already been verified.
                        candidate.status = previous.status
                        candidate.verification_id = previous.verification_id
            payload = record.model_dump(mode="json")
            cur.execute(
                """
                INSERT OR REPLACE INTO impacts (
                    id, created_at, project, environment, git_commit, git_branch,
                    base_ref, head_ref, schema_version, previous_schema_version,
                    affected_count, summary, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    created,
                    record.project,
                    record.environment,
                    record.git_commit,
                    record.git_branch,
                    record.base_ref,
                    record.head_ref,
                    record.schema_version,
                    record.previous_schema_version,
                    affected_count,
                    record.summary,
                    json.dumps(payload),
                ),
            )
            for candidate in record.fix_candidates:
                cur.execute(
                    """
                    INSERT OR REPLACE INTO fix_candidates (
                        id, impact_id, kind, title, status, target_queries, created_at, updated_at, data
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candidate.id,
                        record.id,
                        candidate.kind,
                        candidate.title,
                        candidate.status,
                        json.dumps(candidate.target_queries),
                        created,
                        now,
                        json.dumps(candidate.model_dump(mode="json")),
                    ),
                )
        return record

    def get_impact(self, impact_id: str) -> Optional[ImpactRecord]:
        row = self._conn.execute("SELECT data FROM impacts WHERE id = ?", (impact_id,)).fetchone()
        if row is None:
            return None
        record = ImpactRecord.model_validate(json.loads(row["data"]))
        # Candidate verification state lives in fix_candidates and may change
        # after the impact record was written; overlay the latest status.
        for candidate in record.fix_candidates:
            current = self._conn.execute(
                "SELECT status, data FROM fix_candidates WHERE id = ?",
                (candidate.id,),
            ).fetchone()
            if current is None:
                continue
            candidate.status = current["status"]
            try:
                candidate.verification_id = FixCandidate.model_validate(
                    json.loads(current["data"])
                ).verification_id
            except Exception:
                pass
        return record

    def list_impacts(
        self,
        *,
        project: Optional[str] = None,
        schema_version: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, created_at, project, environment, git_commit, git_branch, base_ref, head_ref, "
            "schema_version, previous_schema_version, affected_count, summary FROM impacts"
        )
        where: list[str] = []
        params: list[Any] = []
        if project:
            where.append("project = ?")
            params.append(project)
        if schema_version:
            where.append("schema_version = ?")
            params.append(schema_version)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def latest_impact(self) -> Optional[ImpactRecord]:
        rows = self.list_impacts(limit=1)
        if not rows:
            return None
        return self.get_impact(rows[0]["id"])

    def delete_impact(self, impact_id: str) -> bool:
        with self._tx() as cur:
            cur.execute("DELETE FROM fix_candidates WHERE impact_id = ?", (impact_id,))
            cur.execute("DELETE FROM verifications WHERE impact_id = ?", (impact_id,))
            cur.execute("DELETE FROM impacts WHERE id = ?", (impact_id,))
            return cur.rowcount > 0

    def get_fix_candidate(self, candidate_id: str) -> Optional[FixCandidate]:
        row = self._conn.execute("SELECT data FROM fix_candidates WHERE id = ?", (candidate_id,)).fetchone()
        if row is None:
            return None
        return FixCandidate.model_validate(json.loads(row["data"]))

    def list_fix_candidates(self, impact_id: Optional[str] = None) -> list[FixCandidate]:
        if impact_id:
            rows = self._conn.execute(
                "SELECT data FROM fix_candidates WHERE impact_id = ? ORDER BY id", (impact_id,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT data FROM fix_candidates ORDER BY updated_at DESC").fetchall()
        return [FixCandidate.model_validate(json.loads(r["data"])) for r in rows]

    def save_verification(self, result: VerificationResult) -> VerificationResult:
        if not result.id:
            result.id = uuid.uuid4().hex[:12]
        with self._tx() as cur:
            cur.execute(
                """
                INSERT OR REPLACE INTO verifications (
                    id, created_at, project, impact_id, fix_candidate_id, verdict, resolved,
                    environment, isolation_mode, git_commit, schema_version_before,
                    schema_version_after, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.id,
                    result.created_at.isoformat(),
                    result.project,
                    result.impact_id,
                    result.fix_candidate_id,
                    result.verdict,
                    1 if result.resolved else 0,
                    result.environment,
                    result.isolation_mode,
                    result.git_commit,
                    result.schema_version_before,
                    result.schema_version_after,
                    result.model_dump_json(),
                ),
            )
            candidate_ids = list(
                dict.fromkeys(
                    ([result.fix_candidate_id] if result.fix_candidate_id else [])
                    + [cid for cid in result.fix_candidate_ids if cid]
                )
            )
            if candidate_ids:
                status = {
                    "resolved": "verified_resolved",
                    "partially_resolved": "verified_partially_resolved",
                    "not_resolved": "verified_not_resolved",
                    "worse": "verified_worse",
                    "inconclusive": "inconclusive",
                }.get(result.verdict, "inconclusive")
                for candidate_id in candidate_ids:
                    row = cur.execute(
                        "SELECT data FROM fix_candidates WHERE id = ?", (candidate_id,)
                    ).fetchone()
                    if row is None:
                        continue
                    candidate = FixCandidate.model_validate(json.loads(row["data"]))
                    candidate.status = status
                    candidate.verification_id = result.id
                    cur.execute(
                        "UPDATE fix_candidates SET status = ?, updated_at = ?, data = ? WHERE id = ?",
                        (status, _now(), json.dumps(candidate.model_dump(mode="json")), candidate.id),
                    )
        return result

    def get_verification(self, verification_id: str) -> Optional[VerificationResult]:
        row = self._conn.execute(
            "SELECT data FROM verifications WHERE id = ?", (verification_id,)
        ).fetchone()
        if row is None:
            return None
        return VerificationResult.model_validate(json.loads(row["data"]))

    def list_verifications(
        self,
        *,
        impact_id: Optional[str] = None,
        fix_candidate_id: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, created_at, project, impact_id, fix_candidate_id, verdict, resolved, "
            "environment, isolation_mode, git_commit, schema_version_before, schema_version_after "
            "FROM verifications"
        )
        where: list[str] = []
        params: list[Any] = []
        if impact_id:
            where.append("impact_id = ?")
            params.append(impact_id)
        if fix_candidate_id:
            where.append("fix_candidate_id = ?")
            params.append(fix_candidate_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["resolved"] = bool(item["resolved"])
            results.append(item)
        return results

    # -- runtime captures --------------------------------------------------
    def save_runtime_capture(
        self,
        capture: RuntimeCapture,
        *,
        label: Optional[str] = None,
        analysis: Optional[RuntimeAnalysis] = None,
    ) -> RuntimeCapture:
        """Persist a runtime capture and optional analysis (additive table).

        Re-saving the same capture id keeps the original ``created_at`` and,
        when not supplied, the previous label/analysis.
        """
        if not capture.id:
            raise StorageError("Runtime capture has no id; call RuntimeRecorder.finish() first.")
        created = _now()
        query_count = sum(len(request.queries) for request in capture.requests)
        with self._tx() as cur:
            existing = cur.execute(
                "SELECT created_at, label, nplusone_findings, analysis "
                "FROM runtime_captures WHERE id = ?",
                (capture.id,),
            ).fetchone()
            if existing is not None:
                created = existing["created_at"] or created
                effective_label = label if label is not None else existing["label"]
                if analysis is not None:
                    analysis_json = analysis.model_dump_json()
                    nplusone = len(analysis.nplusone_findings)
                else:
                    analysis_json = existing["analysis"]
                    nplusone = int(existing["nplusone_findings"] or 0)
            else:
                effective_label = label
                analysis_json = analysis.model_dump_json() if analysis is not None else None
                nplusone = len(analysis.nplusone_findings) if analysis is not None else 0
            metadata = capture.metadata
            cur.execute(
                """
                INSERT OR REPLACE INTO runtime_captures (
                    id, created_at, label, service, environment, git_commit, git_branch,
                    request_count, query_count, nplusone_findings, sample_rate, data, analysis
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    capture.id,
                    created,
                    effective_label,
                    metadata.service,
                    metadata.environment,
                    metadata.git_commit,
                    metadata.git_branch,
                    len(capture.requests),
                    query_count,
                    nplusone,
                    metadata.sample_rate,
                    capture.model_dump_json(),
                    analysis_json,
                ),
            )
        return capture

    def get_runtime_capture(self, capture_id: str) -> Optional[RuntimeCapture]:
        row = self._conn.execute(
            "SELECT data FROM runtime_captures WHERE id = ?", (capture_id,)
        ).fetchone()
        if row is None:
            return None
        try:
            return RuntimeCapture.model_validate(json.loads(row["data"]))
        except Exception as exc:
            raise StorageError(f"Stored runtime capture {capture_id} is invalid: {exc}") from exc

    def get_runtime_capture_by_label(self, label: str) -> Optional[RuntimeCapture]:
        row = self._conn.execute(
            "SELECT id FROM runtime_captures WHERE label = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (label,),
        ).fetchone()
        if row is None:
            return None
        return self.get_runtime_capture(row["id"])

    def get_runtime_analysis(self, capture_id: str) -> Optional[RuntimeAnalysis]:
        row = self._conn.execute(
            "SELECT analysis FROM runtime_captures WHERE id = ?", (capture_id,)
        ).fetchone()
        if row is None or not row["analysis"]:
            return None
        try:
            return RuntimeAnalysis.model_validate(json.loads(row["analysis"]))
        except Exception as exc:
            raise StorageError(f"Stored runtime analysis for {capture_id} is invalid: {exc}") from exc

    def list_runtime_captures(
        self, *, label: Optional[str] = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, created_at, label, service, environment, git_commit, git_branch, "
            "request_count, query_count, nplusone_findings, sample_rate FROM runtime_captures"
        )
        params: list[Any] = []
        if label is not None:
            sql += " WHERE label = ?"
            params.append(label)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def delete_runtime_capture(self, capture_id: str) -> bool:
        with self._tx() as cur:
            cur.execute("DELETE FROM runtime_captures WHERE id = ?", (capture_id,))
            return cur.rowcount > 0

    def runtime_stats(self) -> dict[str, int]:
        count = int(
            self._conn.execute("SELECT COUNT(*) AS n FROM runtime_captures").fetchone()["n"]
        )
        return {"runtime_captures": count}

    def impact_stats(self) -> dict[str, int]:
        def count(table: str) -> int:
            return int(self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

        return {
            "impacts": count("impacts"),
            "fix_candidates": count("fix_candidates"),
            "verifications": count("verifications"),
        }

    def stats(self) -> dict[str, int]:
        def count(table: str) -> int:
            return int(self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])

        return {
            "baselines": count("baselines"),
            "labels": int(self._conn.execute("SELECT COUNT(DISTINCT label) AS n FROM baseline_labels").fetchone()["n"]),
            "runs": count("runs"),
            "comparisons": count("comparisons"),
            "reports": count("reports"),
        }


def _parse_dt(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def open_store(path: str | Path) -> SQLiteStore:
    return SQLiteStore(path)


__all__ = ["SQLiteStore", "open_store", "baseline_from_metrics", "compute_baseline_id"]
