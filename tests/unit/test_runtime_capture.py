"""Unit tests for runtime capture JSON persistence and reference resolution."""

from __future__ import annotations

import os

import pytest

from traceimpact.errors import ConfigurationError, StorageError
from traceimpact.models.runtime import RuntimeCapture
from traceimpact.runtime.capture import load_capture_file, resolve_capture_ref, write_capture
from traceimpact.runtime.recorder import RuntimeRecorder


def _capture() -> RuntimeCapture:
    recorder = RuntimeRecorder(
        project="capture-project",
        service="capture-service",
        environment="test",
        auto_git=False,
    )
    with recorder.request(endpoint="/api/orders/{id}", method="get", backend="capture"):
        recorder.record_query(
            "SELECT * FROM orders WHERE customer_id = %s AND email = %s",
            ("customer-42", "private@example.com"),
            duration_ms=2.5,
            rows=3,
        )
    return recorder.finish()


def test_write_and_load_capture_roundtrip_contains_no_raw_parameters(tmp_path):
    capture = _capture()
    capture.metadata.attributes["label-note"] = "café"
    capture.requests[0].attributes["tenant"] = "tenant-a"
    target = tmp_path / "nested" / "before.json"

    written = write_capture(capture, target)
    assert written == target
    text = target.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert "private@example.com" not in text
    assert "customer-42" not in text
    assert "café" in text
    loaded = load_capture_file(target)
    assert loaded == capture
    assert loaded.requests[0].endpoint == "/api/orders/{id}"
    assert loaded.requests[0].method == "GET"
    assert loaded.requests[0].queries[0].sql.startswith(
        "SELECT * FROM orders WHERE customer_id = %s AND email = %s"
    )


def test_write_capture_overwrites_existing_target_atomically(tmp_path, monkeypatch):
    target = tmp_path / "capture.json"
    target.write_text("old content", encoding="utf-8")
    first = _capture()
    write_capture(first, target)
    assert load_capture_file(target) == first
    second = _capture()
    second.project = "second-project"
    write_capture(second, target)
    assert load_capture_file(target).project == "second-project"
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode only")
def test_write_capture_sets_owner_only_permissions(tmp_path):
    target = write_capture(_capture(), tmp_path / "capture.json")
    assert target.stat().st_mode & 0o777 == 0o600


def test_write_failure_cleans_temp_file_and_preserves_existing_target(tmp_path, monkeypatch):
    target = tmp_path / "capture.json"
    target.write_text("previous", encoding="utf-8")

    def fail_replace(src, dst):
        raise OSError("disk read-only")

    monkeypatch.setattr("traceimpact.runtime.capture.os.replace", fail_replace)
    with pytest.raises(StorageError, match="Could not write runtime capture"):
        write_capture(_capture(), target)

    assert target.read_text(encoding="utf-8") == "previous"
    assert list(tmp_path.glob(".*.tmp")) == []


def test_write_failure_when_parent_cannot_be_created_is_storage_error(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("file", encoding="utf-8")
    with pytest.raises(StorageError, match="Could not write runtime capture"):
        write_capture(_capture(), blocker / "capture.json")


def test_load_missing_and_directory_capture_are_configuration_errors(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ConfigurationError, match="Runtime capture not found") as missing_info:
        load_capture_file(missing)
    assert missing_info.value.hint
    assert missing_info.value.exit_code == 2

    directory = tmp_path / "captures"
    directory.mkdir()
    with pytest.raises(ConfigurationError, match="path is a directory"):
        load_capture_file(directory)


def test_load_capture_rejects_invalid_utf8_json_and_non_object(tmp_path):
    invalid_utf8 = tmp_path / "invalid-utf8.json"
    invalid_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ConfigurationError, match="not valid UTF-8"):
        load_capture_file(invalid_utf8)

    invalid_json = tmp_path / "invalid.json"
    invalid_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid runtime capture JSON"):
        load_capture_file(invalid_json)

    non_object = tmp_path / "list.json"
    non_object.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="top-level JSON value must be an object"):
        load_capture_file(non_object)


def test_load_capture_rejects_schema_invalid_payload(tmp_path):
    invalid = tmp_path / "invalid-schema.json"
    invalid.write_text('{"requests": "not-a-list"}', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid runtime capture"):
        load_capture_file(invalid)

    wrong_metadata = tmp_path / "wrong-metadata.json"
    wrong_metadata.write_text('{"metadata": {"sample_rate": 5}}', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid runtime capture"):
        load_capture_file(wrong_metadata)


def test_resolve_capture_reference_reads_files_and_stored_labels(tmp_path):
    capture = _capture()
    path = write_capture(capture, tmp_path / "stored-source.json")
    assert resolve_capture_ref(str(path)) == capture

    requested: list[str] = []

    def getter(label: str):
        requested.append(label)
        return capture if label == "before" else None

    assert resolve_capture_ref("stored:before", get_stored=getter) == capture
    assert resolve_capture_ref("stored:  before  ", get_stored=getter) == capture
    assert requested == ["before", "before"]

    with pytest.raises(ConfigurationError, match="No stored runtime capture with label 'missing'") as info:
        resolve_capture_ref("stored:missing", get_stored=getter)
    assert info.value.hint
    assert requested[-1] == "missing"


def test_resolve_stored_reference_requires_label_and_store():
    with pytest.raises(ConfigurationError, match="Empty label in stored capture reference"):
        resolve_capture_ref("stored:   ")
    with pytest.raises(ConfigurationError, match="require a metadata store"):
        resolve_capture_ref("stored:before")
