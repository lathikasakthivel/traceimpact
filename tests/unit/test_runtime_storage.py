"""Unit tests for additive runtime-capture persistence in the SQLite store."""

from __future__ import annotations

import sqlite3

import pytest

from traceimpact.errors import StorageError
from traceimpact.models.runtime import RuntimeAnalysis, RuntimeCapture
from traceimpact.runtime.analyzer import analyze_capture
from traceimpact.runtime.recorder import RuntimeRecorder
from traceimpact.storage.sqlite_store import SQLiteStore, open_store


def _capture(*, endpoint: str = "/api/orders/{id}", requests: int = 1) -> tuple[RuntimeCapture, RuntimeAnalysis]:
    recorder = RuntimeRecorder(
        project="storage-project",
        service="orders",
        environment="test",
        auto_git=False,
    )
    for _ in range(requests):
        with recorder.request(endpoint=endpoint, method="GET", backend="orders"):
            for index in range(6):
                recorder.record_query(
                    "SELECT * FROM order_items WHERE order_id = %s",
                    (index,),
                    duration_ms=1.0,
                    rows=1,
                )
    capture = recorder.finish()
    return capture, analyze_capture(capture)


def test_runtime_capture_and_analysis_roundtrip_does_not_change_existing_stats(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        assert store.runtime_stats() == {"runtime_captures": 0}
        capture, analysis = _capture()
        saved = store.save_runtime_capture(capture, label="before", analysis=analysis)
        assert saved == capture
        assert store.runtime_stats() == {"runtime_captures": 1}
        # Existing aggregate stats contract stays unchanged for 0.4.0 callers.
        assert store.stats() == {
            "baselines": 0,
            "labels": 0,
            "runs": 0,
            "comparisons": 0,
            "reports": 0,
        }

        loaded = store.get_runtime_capture(capture.id)
        assert loaded == capture
        assert store.get_runtime_capture_by_label("before") == capture
        assert store.get_runtime_analysis(capture.id) == analysis
        rows = store.list_runtime_captures()
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == capture.id
        assert row["label"] == "before"
        assert row["service"] == "orders"
        assert row["environment"] == "test"
        assert row["request_count"] == 1
        assert row["query_count"] == 6
        assert row["nplusone_findings"] == 1
        assert row["sample_rate"] == 1.0
        assert "data" not in row and "analysis" not in row
    finally:
        store.close()


def test_missing_captures_and_analysis_return_none(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        assert store.get_runtime_capture("missing") is None
        assert store.get_runtime_capture_by_label("missing") is None
        assert store.get_runtime_analysis("missing") is None
        assert store.list_runtime_captures(label="missing") == []
    finally:
        store.close()


def test_resaving_same_capture_id_preserves_created_at_label_and_analysis(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        capture, analysis = _capture()
        store.save_runtime_capture(capture, label="before", analysis=analysis)
        original_created = store.list_runtime_captures()[0]["created_at"]
        original_analysis = store.get_runtime_analysis(capture.id)

        updated = capture.model_copy(deep=True)
        updated.requests[0].backend = "updated-backend"
        store.save_runtime_capture(updated)
        reloaded = store.get_runtime_capture(capture.id)
        assert reloaded is not None
        assert reloaded.requests[0].backend == "updated-backend"
        assert store.list_runtime_captures()[0]["label"] == "before"
        assert store.list_runtime_captures()[0]["created_at"] == original_created
        assert store.get_runtime_analysis(capture.id) == original_analysis

        store.save_runtime_capture(updated, label="after")
        assert store.get_runtime_capture_by_label("before") is None
        assert store.get_runtime_capture_by_label("after") == updated
        assert store.runtime_stats() == {"runtime_captures": 1}

        empty_analysis = RuntimeAnalysis(id="rta_replacement", capture_id=capture.id)
        store.save_runtime_capture(updated, analysis=empty_analysis)
        assert store.runtime_stats() == {"runtime_captures": 1}
        assert store.get_runtime_analysis(capture.id) == empty_analysis
        assert store.list_runtime_captures()[0]["nplusone_findings"] == 0
    finally:
        store.close()


def test_list_filters_limits_and_label_resolves_latest_capture(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        first, _ = _capture(endpoint="/api/first")
        second, _ = _capture(endpoint="/api/second", requests=2)
        store.save_runtime_capture(first, label="shared")
        store.save_runtime_capture(second, label="shared")

        shared = store.list_runtime_captures(label="shared")
        assert {row["id"] for row in shared} == {first.id, second.id}
        assert store.get_runtime_capture_by_label("shared") == second
        assert len(store.list_runtime_captures(limit=1)) == 1

        # Re-saving the same capture id with a new label moves its sole label.
        store.save_runtime_capture(first, label="other")
        assert [row["id"] for row in store.list_runtime_captures(label="other")] == [first.id]
        assert [row["id"] for row in store.list_runtime_captures(label="shared")] == [second.id]
        assert store.get_runtime_capture_by_label("other") == first

        # Explicitly assert newest-by-created_at/rowid resolution for a label
        # with two distinct captures in known insertion order.
        newer, _ = _capture(endpoint="/api/newer")
        store.save_runtime_capture(second, label="latest")
        store.save_runtime_capture(newer, label="latest")
        resolved = store.get_runtime_capture_by_label("latest")
        assert resolved is not None
        assert resolved.id == newer.id
    finally:
        store.close()


def test_delete_runtime_capture_and_analysis(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        capture, analysis = _capture()
        store.save_runtime_capture(capture, label="temp", analysis=analysis)
        assert store.delete_runtime_capture(capture.id) is True
        assert store.delete_runtime_capture(capture.id) is False
        assert store.runtime_stats() == {"runtime_captures": 0}
        assert store.get_runtime_capture(capture.id) is None
        assert store.get_runtime_capture_by_label("temp") is None
        assert store.get_runtime_analysis(capture.id) is None
    finally:
        store.close()


def test_save_runtime_capture_requires_an_id(tmp_path):
    store = open_store(tmp_path / "traceimpact.db")
    try:
        with pytest.raises(StorageError, match="no id"):
            store.save_runtime_capture(RuntimeCapture())
        assert store.runtime_stats() == {"runtime_captures": 0}
    finally:
        store.close()


def test_corrupted_stored_capture_or_analysis_is_reported_as_storage_error(tmp_path):
    db_path = tmp_path / "traceimpact.db"
    store = open_store(db_path)
    try:
        capture, analysis = _capture()
        store.save_runtime_capture(capture, label="before", analysis=analysis)
    finally:
        store.close()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE runtime_captures SET data = ? WHERE id = ?",
            ('{"requests": "not-a-list"}', capture.id),
        )
        conn.commit()
    finally:
        conn.close()

    store = open_store(db_path)
    try:
        with pytest.raises(StorageError, match="Stored runtime capture .* is invalid"):
            store.get_runtime_capture(capture.id)
        with pytest.raises(StorageError, match="is invalid"):
            store.get_runtime_capture_by_label("before")
        # Analysis is still readable independently.
        assert store.get_runtime_analysis(capture.id) == analysis
    finally:
        store.close()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE runtime_captures SET data = ?, analysis = ? WHERE id = ?",
            (capture.model_dump_json(), '{"endpoints": "not-a-list"}', capture.id),
        )
        conn.commit()
    finally:
        conn.close()

    store = open_store(db_path)
    try:
        assert store.get_runtime_capture(capture.id) == capture
        with pytest.raises(StorageError, match="Stored runtime analysis .* is invalid"):
            store.get_runtime_analysis(capture.id)
    finally:
        store.close()


def test_opening_a_pre_runtime_database_adds_table_without_touching_existing_data(tmp_path):
    db_path = tmp_path / "old-0.4.0.db"
    store = open_store(db_path)
    try:
        store.save_report(kind="check", format="json", path="reports/check.json", metadata={"ok": True})
        assert store.stats()["reports"] == 1
    finally:
        store.close()

    # Simulate a 0.4.0 database: the additive runtime table did not exist.
    conn = sqlite3.connect(str(db_path))
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "runtime_captures" in tables
        conn.execute("DROP TABLE runtime_captures")
        conn.commit()
        assert "runtime_captures" not in {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()

    reopened = open_store(db_path)
    try:
        assert reopened.stats()["reports"] == 1
        assert len(reopened.list_reports()) == 1
        assert reopened.runtime_stats() == {"runtime_captures": 0}
        capture, analysis = _capture()
        reopened.save_runtime_capture(capture, label="migrated", analysis=analysis)
        assert reopened.get_runtime_capture_by_label("migrated") == capture
        assert reopened.get_runtime_analysis(capture.id) == analysis
        assert reopened.stats()["reports"] == 1
    finally:
        reopened.close()


def test_runtime_tables_survive_store_context_manager(tmp_path):
    db_path = tmp_path / "context.db"
    capture, analysis = _capture()
    with SQLiteStore(db_path) as store:
        store.save_runtime_capture(capture, label="ctx", analysis=analysis)
    with SQLiteStore(db_path) as store:
        assert store.get_runtime_capture_by_label("ctx") == capture
        assert store.get_runtime_analysis(capture.id) == analysis
