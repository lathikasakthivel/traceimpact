"""Unit tests for ``planguard runtime analyze`` and ``planguard runtime compare``."""

from __future__ import annotations

import importlib
import io
import json

import pytest
from click.testing import CliRunner
from rich.console import Console

from planguard.cli import helpers as helpers_module
from planguard.cli.commands import runtime as runtime_module
from planguard.cli.main import cli
main_module = importlib.import_module("planguard.cli.main")
from planguard.models.runtime import (
    QueryEvent,
    RuntimeCapture,
    RuntimeCaptureMetadata,
    RuntimeRequest,
)
from planguard.runtime.capture import write_capture


def _runner() -> CliRunner:
    """Keep stdout/stderr separated on Click 8.1-8.5+.

    Click 8.2 removed the ``mix_stderr`` argument and made ``Result.output``
    include stderr; ``Result.stdout``/``Result.stderr`` are separate on both
    old and new versions when the runner captures them.
    """
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


N_PLUS_ONE_SQL = "SELECT * FROM order_items WHERE order_id = %s"
OUTER_SQL = "SELECT * FROM orders WHERE customer_id = %s"
ITEMS_BATCH_SQL = "SELECT * FROM order_items WHERE order_id IN (%s, %s)"


class _ConsoleCapture:
    def __init__(self) -> None:
        self.stream = io.StringIO()
        self.console = Console(
            file=self.stream,
            width=220,
            force_terminal=False,
            color_system=None,
            legacy_windows=False,
        )

    def clear(self) -> None:
        self.stream.seek(0)
        self.stream.truncate(0)

    @property
    def text(self) -> str:
        return self.stream.getvalue()


@pytest.fixture
def capture_console(monkeypatch):
    cap = _ConsoleCapture()
    for module in (helpers_module, main_module, runtime_module):
        monkeypatch.setattr(module, "console", cap.console)
    return cap


def _project(tmp_path, *, runtime_extra: str = "") -> object:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "planguard.yml").write_text(
        "project: runtime-cli\n"
        "metadata:\n"
        "  path: .planguard/planguard.db\n"
        "runtime:\n"
        "  min_repetitions: 5\n"
        "  min_distinct_bindings: 2\n"
        "  min_requests_for_comparison: 3\n" + runtime_extra,
        encoding="utf-8",
    )
    return root


def _config_path(root) -> str:
    return str(root / "planguard.yml")


def _request(
    index: int,
    *,
    endpoint: str = "/api/orders/{id}",
    method: str = "GET",
    execution_count: int = 6,
    varying: bool = True,
    duration_ms: float = 100.0,
    query_duration_ms: float = 1.0,
    sql: str = N_PLUS_ONE_SQL,
) -> RuntimeRequest:
    queries: list[QueryEvent] = []
    for position in range(1, execution_count + 1):
        binding = f"order-{index}-{position}" if varying else "constant"
        queries.append(
            QueryEvent(
                seq=position,
                sql=sql,
                fingerprint="fp_items" if sql == N_PLUS_ONE_SQL else f"fp_{len(sql)}",
                shape_key=sql,
                statement_type="select",
                bindings=1,
                binding_key=binding,
                duration_ms=query_duration_ms,
                rows=1,
            )
        )
    return RuntimeRequest(
        id=f"req_{index}",
        endpoint=endpoint,
        method=method,
        endpoint_source="explicit",
        mapping_source="observed",
        backend="orders",
        status_code=200,
        duration_ms=duration_ms,
        queries=queries,
    )


def _capture(
    requests: list[RuntimeRequest],
    *,
    capture_id: str,
    **metadata,
) -> RuntimeCapture:
    return RuntimeCapture(
        id=capture_id,
        project="runtime-cli",
        metadata=RuntimeCaptureMetadata(**metadata),
        requests=requests,
    )


def _improved_pair():
    before_requests = [
        _request(index, execution_count=6, varying=True, duration_ms=100.0)
        for index in range(1, 4)
    ]
    after_requests: list[RuntimeRequest] = []
    for index in range(1, 4):
        after_requests.append(
            RuntimeRequest(
                id=f"after_req_{index}",
                endpoint="/api/orders/{id}",
                method="GET",
                endpoint_source="explicit",
                mapping_source="observed",
                status_code=200,
                duration_ms=50.0,
                queries=[
                    QueryEvent(
                        seq=1,
                        sql=OUTER_SQL,
                        fingerprint="fp_outer",
                        shape_key=OUTER_SQL,
                        statement_type="select",
                        bindings=1,
                        binding_key=f"outer-{index}",
                        duration_ms=1.0,
                        rows=1,
                    ),
                    QueryEvent(
                        seq=2,
                        sql=ITEMS_BATCH_SQL,
                        fingerprint="fp_batch",
                        shape_key=ITEMS_BATCH_SQL,
                        statement_type="select",
                        bindings=2,
                        binding_key=f"batch-{index}",
                        duration_ms=1.0,
                        rows=1,
                    ),
                ],
            )
        )
    return (
        _capture(before_requests, capture_id="rtc_before"),
        _capture(after_requests, capture_id="rtc_after"),
    )


def _write_pair(root):
    before, after = _improved_pair()
    before_path = write_capture(before, root / "before.json")
    after_path = write_capture(after, root / "after.json")
    return before_path, after_path


# ---------------------------------------------------------------------------
# Help surface
# ---------------------------------------------------------------------------


def test_runtime_help_lists_group_and_subcommand_options():
    runner = CliRunner()
    root_help = runner.invoke(cli, ["--help"])
    assert root_help.exit_code == 0
    assert "runtime" in root_help.output

    group_help = runner.invoke(cli, ["runtime", "--help"])
    assert group_help.exit_code == 0
    assert "analyze" in group_help.output
    assert "compare" in group_help.output

    analyze_help = runner.invoke(cli, ["runtime", "analyze", "--help"])
    assert analyze_help.exit_code == 0
    for text in (
        "CAPTURE",
        "--stored",
        "--save-label",
        "--format",
        "--output",
        "--min-repetitions",
        "--min-distinct-bindings",
        "stored:LABEL",
    ):
        assert text in analyze_help.output

    compare_help = runner.invoke(cli, ["runtime", "compare", "--help"])
    assert compare_help.exit_code == 0
    for text in (
        "BEFORE",
        "AFTER",
        "--min-requests",
        "--fail-on-regression",
        "--format",
        "--output",
        "exit",
    ):
        assert text in compare_help.output


# ---------------------------------------------------------------------------
# runtime analyze
# ---------------------------------------------------------------------------


def test_analyze_terminal_renders_n_plus_one_endpoints_mapping_and_correlation(
    tmp_path, capture_console
):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--config",
            _config_path(root),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr + capture_console.text
    out = capture_console.text
    assert "Runtime analysis" in out
    assert "GET /api/orders/{id}" in out
    assert "N+1 candidates (parameter-varying repeats)" in out
    assert "SELECT * FROM order_items WHERE order_id = %s" in out
    assert "high" in out
    assert "Query to endpoint map (observed provenance)" in out
    assert "Request / database correlation (observed samples)" in out
    assert "thresholds: min_repetitions=5 min_distinct_bindings=2" in out
    assert "Redundant DB ms" in out
    # stdout remains free of the Rich rendering when a captured console is used.
    assert result.stdout == ""


def test_analyze_json_is_valid_structured_and_returns_privately_redacted_evidence(
    tmp_path, capture_console
):
    from planguard.runtime.recorder import RuntimeRecorder

    root = _project(tmp_path)
    recorder = RuntimeRecorder(project="runtime-cli", auto_git=False)
    with recorder.request(
        endpoint="/api/orders/{id}",
        method="GET",
        endpoint_source="explicit",
        backend="orders",
    ) as handle:
        for index in range(6):
            recorder.record_query(
                "SELECT * FROM customers WHERE email = 'alice@example.com' AND id = %s",
                ("secret-param-value", index),
                duration_ms=1.0,
                rows=1,
            )
        handle.set_status(200)
    capture = recorder.finish()
    assert "alice@example.com" not in capture.model_dump_json()
    assert "secret-param-value" not in capture.model_dump_json()
    path = write_capture(capture, root / "private.json")
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(path),
            "--format",
            "json",
            "--config",
            _config_path(root),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    payload = json.loads(result.stdout)
    assert payload["capture_id"] == capture.id
    assert payload["endpoints"][0]["operation"] == "GET /api/orders/{id}"
    assert payload["nplusone_findings"][0]["occurrences"] == 1
    assert payload["nplusone_findings"][0]["confidence"] == "high"
    combined = result.output + capture_console.text
    for secret in ("alice@example.com", "secret-param-value"):
        assert secret not in combined
    assert "alice@example.com" not in path.read_text(encoding="utf-8")
    assert "SELECT * FROM customers WHERE email = %s AND id = %s" in payload["nplusone_findings"][0]["sql"]


def test_analyze_defaults_to_all_requests_and_medium_confidence_reason(
    tmp_path, capture_console
):
    root = _project(tmp_path)
    # Different endpoints/sources make the pattern medium confidence rather
    # than high, which must be visible in the terminal reason/table.
    request = _request(1, execution_count=6, varying=True)
    request.endpoint_source = "path_template"
    capture = _capture([request], capture_id="rtc_medium")
    path = write_capture(capture, root / "medium.json")
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(path),
            "--config",
            _config_path(root),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    out = capture_console.text
    assert "medium" in out
    assert "path_template" in out
    assert "confidence" in out.lower()


def test_analyze_save_label_then_read_stored_and_stored_option(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    runner = _runner()
    saved = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--save-label",
            "before-saved",
            "--format",
            "json",
            "--config",
            _config_path(root),
        ],
    )
    assert saved.exit_code == 0, saved.output + saved.stderr
    saved_payload = json.loads(saved.stdout)
    assert "Saved runtime capture rtc_before as label before-saved" in saved.stderr

    by_ref = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            "stored:before-saved",
            "--format",
            "json",
            "--config",
            _config_path(root),
        ],
    )
    assert by_ref.exit_code == 0, by_ref.output + by_ref.stderr
    by_ref_payload = json.loads(by_ref.stdout)
    assert by_ref_payload["capture_id"] == saved_payload["capture_id"]
    assert by_ref_payload["endpoints"] == saved_payload["endpoints"]
    assert by_ref_payload["nplusone_findings"] == saved_payload["nplusone_findings"]
    assert by_ref_payload["summary"] == saved_payload["summary"]

    by_option = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            "--stored",
            "before-saved",
            "--format",
            "json",
            "--config",
            _config_path(root),
        ],
    )
    assert by_option.exit_code == 0, by_option.output + by_option.stderr
    by_option_payload = json.loads(by_option.stdout)
    assert by_option_payload["capture_id"] == saved_payload["capture_id"]
    assert by_option_payload["endpoints"] == saved_payload["endpoints"]
    assert by_option_payload["nplusone_findings"] == saved_payload["nplusone_findings"]
    assert by_option_payload["summary"] == saved_payload["summary"]

    terminal = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            "--stored",
            "before-saved",
            "--config",
            _config_path(root),
        ],
    )
    assert terminal.exit_code == 0, terminal.output + terminal.stderr
    assert "Runtime analysis" in capture_console.text
    assert "N+1 candidates" in capture_console.text


def test_analyze_save_label_terminal_prints_confirmation_to_console(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--save-label",
            "terminal-saved",
            "--config",
            _config_path(root),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    assert "Saved runtime capture" in capture_console.text
    assert "terminal-saved" in capture_console.text


def test_analyze_output_file_writes_json_analysis_and_confirms(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    output_path = tmp_path / "out" / "analysis.json"
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--config",
            _config_path(root),
            "--format",
            "terminal",
            "-o",
            str(output_path),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["capture_id"] == "rtc_before"
    assert payload["nplusone_findings"]
    assert "Runtime analysis written to" in capture_console.text


def test_analyze_cli_threshold_overrides_change_classification(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    runner = _runner()
    elevated = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--format",
            "json",
            "--min-repetitions",
            "7",
            "--config",
            _config_path(root),
        ],
    )
    assert elevated.exit_code == 0, elevated.output + elevated.stderr
    assert json.loads(elevated.stdout)["nplusone_findings"] == []

    distinct = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--format",
            "json",
            "--min-distinct-bindings",
            "7",
            "--config",
            _config_path(root),
        ],
    )
    assert distinct.exit_code == 0, distinct.output + distinct.stderr
    assert json.loads(distinct.stdout)["nplusone_findings"] == []


def test_analyze_errors_are_configuration_errors_exit_2(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    invalid = root / "invalid.json"
    invalid.write_text("{not valid json", encoding="utf-8")
    runner = _runner()

    cases = [
        (["runtime", "analyze", "--config", _config_path(root)], "No runtime capture specified"),
        (
            [
                "runtime",
                "analyze",
                str(before_path),
                "--stored",
                "before",
                "--config",
                _config_path(root),
            ],
            "either a capture path/reference or --stored",
        ),
        (
            [
                "runtime",
                "analyze",
                str(root / "missing.json"),
                "--config",
                _config_path(root),
            ],
            "Runtime capture not found",
        ),
        (
            ["runtime", "analyze", str(invalid), "--config", _config_path(root)],
            "Invalid runtime capture JSON",
        ),
        (
            ["runtime", "analyze", "stored:", "--config", _config_path(root)],
            "Empty stored capture label",
        ),
        (
            [
                "runtime",
                "analyze",
                "stored:missing",
                "--config",
                _config_path(root),
            ],
            "No stored runtime capture with label 'missing'",
        ),
        (
            [
                "runtime",
                "analyze",
                str(before_path),
                "--stored",
                "label",
                "--save-label",
                " ",
                "--config",
                _config_path(root),
            ],
            "either a capture path/reference or --stored",
        ),
        (
            [
                "runtime",
                "analyze",
                str(before_path),
                "--save-label",
                "   ",
                "--config",
                _config_path(root),
            ],
            "--save-label must not be empty",
        ),
        (
            [
                "runtime",
                "analyze",
                str(before_path),
                "--min-repetitions",
                "1",
                "--config",
                _config_path(root),
            ],
            "Invalid value",
        ),
        (
            [
                "runtime",
                "analyze",
                str(before_path),
                "--format",
                "xml",
                "--config",
                _config_path(root),
            ],
            "Invalid value",
        ),
    ]
    for args, expected in cases:
        capture_console.clear()
        result = runner.invoke(cli, args)
        assert result.exit_code == 2, (args, result.exit_code, result.output, result.stderr, capture_console.text)
        combined = result.output + result.stderr + capture_console.text
        assert expected in combined, (args, combined)


def test_analyze_output_write_failure_is_configuration_error(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, _ = _write_pair(root)
    blocker = tmp_path / "blocked"
    blocker.write_text("file", encoding="utf-8")
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "analyze",
            str(before_path),
            "--config",
            _config_path(root),
            "-o",
            str(blocker / "analysis.json"),
        ],
    )
    assert result.exit_code == 2, result.output + result.stderr + capture_console.text
    assert "Could not write analysis" in capture_console.text


# ---------------------------------------------------------------------------
# runtime compare
# ---------------------------------------------------------------------------


def test_compare_improved_terminal_and_json_output(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, after_path = _write_pair(root)
    runner = _runner()
    terminal = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(before_path),
            str(after_path),
            "--config",
            _config_path(root),
        ],
    )
    assert terminal.exit_code == 0, terminal.output + terminal.stderr + capture_console.text
    out = capture_console.text
    assert "Runtime comparison" in out
    assert "improved" in out
    assert "Structure (observed counts)" in out
    assert "Timing (descriptive; only compared with sufficient samples)" in out
    assert "N+1 occurrences 3 -> 0" in out
    assert "queries/request 6.00 -> 2.00" in out
    assert "Endpoint evidence" in out

    capture_console.clear()
    as_json = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(before_path),
            str(after_path),
            "--format",
            "json",
            "--fail-on-regression",
            "--config",
            _config_path(root),
        ],
    )
    assert as_json.exit_code == 0, as_json.output + as_json.stderr
    payload = json.loads(as_json.stdout)
    assert payload["verdict"] == "improved"
    assert payload["endpoints"][0]["operation"] == "GET /api/orders/{id}"
    assert payload["endpoints"][0]["nplusone_before"] == 3
    assert payload["endpoints"][0]["nplusone_after"] == 0


def test_compare_regressed_exits_10_only_with_fail_on_regression(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, after_path = _write_pair(root)
    runner = _runner()
    regressed = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(after_path),
            str(before_path),
            "--config",
            _config_path(root),
        ],
    )
    assert regressed.exit_code == 0, regressed.output + regressed.stderr
    out = capture_console.text
    assert "regressed" in out
    assert "3 N+1 occurrence(s) still observed after the change." in out

    capture_console.clear()
    gated = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(after_path),
            str(before_path),
            "--fail-on-regression",
            "--config",
            _config_path(root),
        ],
    )
    assert gated.exit_code == 10, gated.output + gated.stderr + capture_console.text
    assert "Runtime comparison failed: overall verdict 'regressed'" in capture_console.text

    # JSON still goes to stdout before the gate raises; the error goes to the
    # CLI error console, so scripts can consume valid JSON from stdout.
    capture_console.clear()
    json_gate = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(after_path),
            str(before_path),
            "--format",
            "json",
            "--fail-on-regression",
            "--config",
            _config_path(root),
        ],
    )
    assert json_gate.exit_code == 10
    assert json.loads(json_gate.stdout)["verdict"] == "regressed"


def test_compare_mixed_overall_exits_10_with_fail_on_regression(tmp_path, capture_console):
    root = _project(tmp_path)
    before_requests = [
        _request(1, endpoint="/api/good", execution_count=6, varying=True, duration_ms=100.0),
        _request(2, endpoint="/api/bad", execution_count=2, varying=False, duration_ms=50.0),
    ]
    after_requests = [
        _request(
            3,
            endpoint="/api/good",
            execution_count=2,
            varying=False,
            duration_ms=50.0,
            sql=OUTER_SQL,
        ),
        _request(4, endpoint="/api/bad", execution_count=6, varying=True, duration_ms=100.0),
    ]
    before_path = write_capture(
        _capture(before_requests, capture_id="rtc_mixed_before"), root / "mixed_before.json"
    )
    after_path = write_capture(
        _capture(after_requests, capture_id="rtc_mixed_after"), root / "mixed_after.json"
    )
    runner = _runner()
    result = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(before_path),
            str(after_path),
            "--format",
            "json",
            "--fail-on-regression",
            "--config",
            _config_path(root),
        ],
    )
    assert result.exit_code == 10, result.output + result.stderr + capture_console.text
    payload = json.loads(result.stdout)
    assert payload["verdict"] == "mixed"
    verdicts = {item["operation"]: item["verdict"] for item in payload["endpoints"]}
    assert verdicts == {"GET /api/bad": "regressed", "GET /api/good": "improved"}


def test_compare_stored_references_optional_output_file_and_min_requests(
    tmp_path, capture_console
):
    root = _project(tmp_path)
    before_path, after_path = _write_pair(root)
    runner = _runner()
    assert (
        runner.invoke(
            cli,
            [
                "runtime",
                "analyze",
                str(before_path),
                "--save-label",
                "compare-before",
                "--format",
                "json",
                "--config",
                _config_path(root),
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli,
            [
                "runtime",
                "analyze",
                str(after_path),
                "--save-label",
                "compare-after",
                "--format",
                "json",
                "--config",
                _config_path(root),
            ],
        ).exit_code
        == 0
    )
    output_path = tmp_path / "out" / "comparison.json"
    result = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            "stored:compare-before",
            "stored:compare-after",
            "--config",
            _config_path(root),
            "-o",
            str(output_path),
        ],
    )
    assert result.exit_code == 0, result.output + result.stderr + capture_console.text
    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert payload["before_label"] == "stored:compare-before"
    assert payload["after_label"] == "stored:compare-after"
    assert payload["verdict"] == "improved"
    assert "Runtime comparison written to" in capture_console.text

    # Very small captures: timing becomes inconclusive unless min-requests is lowered.
    small_before = _capture(
        [_request(1, execution_count=6, varying=True, duration_ms=100.0)],
        capture_id="rtc_small_before",
    )
    small_after = _capture(
        _improved_pair()[1].requests[:1], capture_id="rtc_small_after"
    )
    small_before_path = write_capture(small_before, root / "small_before.json")
    small_after_path = write_capture(small_after, root / "small_after.json")
    default_small = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(small_before_path),
            str(small_after_path),
            "--format",
            "json",
            "--config",
            _config_path(root),
        ],
    )
    assert default_small.exit_code == 0, default_small.output + default_small.stderr
    warnings = json.loads(default_small.stdout)["endpoints"][0]["warnings"]
    assert any("Insufficient requests for timing comparison" in warning for warning in warnings)

    relaxed = runner.invoke(
        cli,
        [
            "runtime",
            "compare",
            str(small_before_path),
            str(small_after_path),
            "--format",
            "json",
            "--min-requests",
            "1",
            "--config",
            _config_path(root),
        ],
    )
    assert relaxed.exit_code == 0, relaxed.output + relaxed.stderr
    assert json.loads(relaxed.stdout)["endpoints"][0]["warnings"] == []


def test_compare_errors_are_configuration_or_click_errors_exit_2(tmp_path, capture_console):
    root = _project(tmp_path)
    before_path, after_path = _write_pair(root)
    runner = _runner()
    cases = [
        (["runtime", "compare", "--config", _config_path(root)], "Missing argument"),
        (
            [
                "runtime",
                "compare",
                str(before_path),
                str(root / "missing.json"),
                "--config",
                _config_path(root),
            ],
            "Runtime capture not found",
        ),
        (
            [
                "runtime",
                "compare",
                "stored:",
                str(after_path),
                "--config",
                _config_path(root),
            ],
            "Empty stored capture label",
        ),
        (
            [
                "runtime",
                "compare",
                "stored:missing",
                str(after_path),
                "--config",
                _config_path(root),
            ],
            "No stored runtime capture with label 'missing'",
        ),
        (
            [
                "runtime",
                "compare",
                str(before_path),
                str(after_path),
                "--min-requests",
                "0",
                "--config",
                _config_path(root),
            ],
            "Invalid value",
        ),
    ]
    for args, expected in cases:
        capture_console.clear()
        result = runner.invoke(cli, args)
        assert result.exit_code == 2, (args, result.exit_code, result.output, result.stderr, capture_console.text)
        combined = result.output + result.stderr + capture_console.text
        assert expected in combined, (args, combined)
