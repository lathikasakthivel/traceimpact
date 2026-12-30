"""Tests for the CLI command surface that does not require a database."""

from __future__ import annotations

import json

from click.testing import CliRunner

from traceimpact.cli.commands import core
from traceimpact.cli.main import cli
from traceimpact.models.baseline import Baseline
from traceimpact.models.benchmark import BenchmarkRun
from traceimpact.models.regression import ComparisonReport, RegressionFinding
from traceimpact.models.report import AnalysisReport
from traceimpact.storage.sqlite_store import SQLiteStore
from traceimpact.version import __version__


def invoke(*args: str):
    return CliRunner().invoke(cli, list(args))


def _invoke_separated(*args: str):
    """Run the CLI with stdout and stderr captured separately on Click 8.1-8.5."""
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    return runner.invoke(cli, list(args))


def test_version_command_and_option():
    result = invoke("version")
    assert result.exit_code == 0
    assert __version__ in result.output

    option = invoke("--version")
    assert option.exit_code == 0
    assert __version__ in option.output


def test_help_lists_all_commands():
    result = invoke("--help")
    assert result.exit_code == 0
    for command in (
        "init",
        "analyze",
        "benchmark",
        "compare",
        "baseline",
        "report",
        "index",
        "gate",
        "workload",
        "code",
        "doctor",
        "serve",
        "version",
    ):
        assert command in result.output


def test_init_creates_project_files(tmp_path):
    target = tmp_path / "proj"
    result = invoke("init", "--dir", str(target), "--database-url", "postgresql://u@h/db")
    assert result.exit_code == 0, result.output
    assert (target / "traceimpact.yml").is_file()
    assert (target / "queries" / "example.sql").is_file()
    assert (target / ".traceimpact").is_dir()

    yaml_text = (target / "traceimpact.yml").read_text(encoding="utf-8")
    assert "postgresql://u@h/db" in yaml_text

    # Running init again without --force is a configuration error (exit 2).
    again = invoke("init", "--dir", str(target))
    assert again.exit_code == 2
    assert (target / "traceimpact.yml").read_text(encoding="utf-8") == yaml_text

    # --force overwrites the configuration with defaults.
    forced = invoke("init", "--dir", str(target), "--force", "--no-example")
    assert forced.exit_code == 0, forced.output
    assert "postgresql://u@h/db" not in (target / "traceimpact.yml").read_text(encoding="utf-8")
    # Existing files are not deleted by --force.
    assert (target / "queries" / "example.sql").is_file()

    # A fresh project initialised with --no-example has no query file.
    fresh = tmp_path / "fresh"
    assert invoke("init", "--dir", str(fresh), "--no-example").exit_code == 0
    assert not (fresh / "queries" / "example.sql").exists()


def test_baseline_list_empty_project(tmp_path):
    project = tmp_path / "p"
    assert invoke("init", "--dir", str(project), "--no-example").exit_code == 0

    result = invoke("baseline", "list", "--config", str(project / "traceimpact.yml"))
    assert result.exit_code == 0

    as_json = invoke("baseline", "list", "--config", str(project / "traceimpact.yml"), "--json")
    assert as_json.exit_code == 0
    assert json.loads(as_json.output) == []


def test_baseline_export_import_roundtrip(tmp_path):
    project = tmp_path / "p"
    assert invoke("init", "--dir", str(project), "--no-example").exit_code == 0
    config_path = project / "traceimpact.yml"

    # Seed one baseline through the store (benchmarking needs PostgreSQL).
    store = SQLiteStore(project / ".traceimpact" / "traceimpact.db")
    store.save_baseline(
        Baseline(
            id="b" * 16,
            query_fingerprint="fp",
            query_id="q1",
            query_name="q1",
            sql="SELECT 1",
        ),
        label="main",
    )
    store.close()

    export_file = tmp_path / "baselines.json"
    exported = invoke("baseline", "export", "--config", str(config_path), "-o", str(export_file))
    assert exported.exit_code == 0, exported.output
    data = json.loads(export_file.read_text(encoding="utf-8"))
    assert len(data) == 1 and data[0]["id"] == "b" * 16

    imported = invoke(
        "baseline", "import", str(export_file), "--config", str(config_path), "--label", "imported"
    )
    assert imported.exit_code == 0, imported.output

    listed = invoke("baseline", "list", "--config", str(config_path), "--label", "imported", "--json")
    assert listed.exit_code == 0
    assert [b["id"] for b in json.loads(listed.output)] == ["b" * 16]


def test_unknown_command_exits_nonzero():
    result = invoke("does-not-exist")
    assert result.exit_code != 0


def test_commands_accept_config_option(tmp_path):
    for args in (
        ["analyze", "--help"],
        ["benchmark", "--help"],
        ["compare", "--help"],
        ["gate", "--help"],
        ["report", "--help"],
        ["index", "recommend", "--help"],
        ["workload", "profile", "--help"],
        ["code", "extract", "--help"],
        ["doctor", "--help"],
    ):
        result = invoke(*args)
        assert result.exit_code == 0, (args, result.output)
        assert "--config" in result.output or args[0] == "workload" or args[0] == "code"


class _DummyStore:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _invoke_gate_without_database(monkeypatch, tmp_path, config_body: str, comparison: ComparisonReport, *extra: str):
    """Run `gate` with the benchmark/comparison/store/report layers stubbed out.

    The failure-policy resolution and exit code path are real; only the parts
    that would need PostgreSQL or write report files are replaced.
    """
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(config_body, encoding="utf-8")
    run = BenchmarkRun(id="run-1", kind="benchmark")
    monkeypatch.setattr(core, "open_store", lambda config: _DummyStore())
    monkeypatch.setattr(core, "_perform_comparison", lambda *a, **k: ([(run, comparison)], "main"))
    monkeypatch.setattr(core, "diagnostics_for_run", lambda run, config: [])
    monkeypatch.setattr(core, "build_report", lambda **kwargs: object())
    monkeypatch.setattr(core, "emit_report", lambda *a, **k: None)
    return invoke(
        "gate",
        "--config",
        str(config_path),
        "--no-html",
        "--no-json",
        "--no-markdown",
        "--format",
        "terminal",
        *extra,
    )


def _finding(severity: str) -> ComparisonReport:
    return ComparisonReport(
        findings=[
            RegressionFinding(
                query_id="q1",
                query_name="q1",
                classification="regression",
                severity=severity,
            )
        ],
        verdict="fail" if severity == "critical" else "warn",
    )


def test_gate_fail_on_precedence_cli_over_ci_over_thresholds(monkeypatch, tmp_path):
    # thresholds.gate_fail_on: none, ci.fail_on: critical
    config = (
        "project: gate-test\n"
        "thresholds:\n"
        "  gate_fail_on: none\n"
        "ci:\n"
        "  baseline: main\n"
        "  fail_on: critical\n"
    )

    # ci.fail_on=critical: a warning regression passes, a critical one fails with 10.
    warning_result = _invoke_gate_without_database(monkeypatch, tmp_path, config, _finding("warning"))
    assert warning_result.exit_code == 0, warning_result.output
    critical_result = _invoke_gate_without_database(monkeypatch, tmp_path, config, _finding("critical"))
    assert critical_result.exit_code == 10, critical_result.output

    # CLI --fail-on overrides ci.fail_on in both directions.
    strict = _invoke_gate_without_database(monkeypatch, tmp_path, config, _finding("warning"), "--fail-on", "warning")
    assert strict.exit_code == 10, strict.output
    relaxed = _invoke_gate_without_database(monkeypatch, tmp_path, config, _finding("critical"), "--fail-on", "none")
    assert relaxed.exit_code == 0, relaxed.output


def test_gate_falls_back_to_thresholds_gate_fail_on_when_ci_fail_on_unset(monkeypatch, tmp_path):
    config_warning = "project: gate-test\nthresholds:\n  gate_fail_on: warning\nci:\n  baseline: main\n"
    result = _invoke_gate_without_database(monkeypatch, tmp_path, config_warning, _finding("warning"))
    assert result.exit_code == 10, result.output

    config_critical = "project: gate-test\nthresholds:\n  gate_fail_on: critical\nci:\n  baseline: main\n"
    result = _invoke_gate_without_database(monkeypatch, tmp_path, config_critical, _finding("warning"))
    assert result.exit_code == 0, result.output

    # Default thresholds.gate_fail_on is "warning".
    config_default = "project: gate-test\n"
    result = _invoke_gate_without_database(monkeypatch, tmp_path, config_default, _finding("warning"))
    assert result.exit_code == 10, result.output


class _ReportStore(_DummyStore):
    def save_report(self, **kwargs):
        return None

    def save_run_as_baselines(self, run, label=None):
        return None


def test_gate_json_output_is_machine_parseable_and_keeps_report_writes(monkeypatch, tmp_path):
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: gate-json\n"
        "ci:\n"
        "  baseline: main\n"
        "  report: gate.html\n"
        "  json_report: gate.json\n"
        "  markdown_report: gate.md\n",
        encoding="utf-8",
    )
    report_dir = tmp_path / "reports"
    single_pair = [(BenchmarkRun(id="run-1", kind="benchmark"), ComparisonReport(verdict="pass", summary="ok"))]
    two_pairs = [
        (BenchmarkRun(id="run-1", kind="benchmark"), ComparisonReport(verdict="pass", summary="ok")),
        (BenchmarkRun(id="run-2", kind="benchmark", dataset_size=100), ComparisonReport(verdict="pass", summary="ok")),
    ]
    selected = {"pairs": single_pair}
    monkeypatch.setattr(core, "open_store", lambda config: _ReportStore())
    monkeypatch.setattr(core, "_perform_comparison", lambda *a, **k: (selected["pairs"], "main"))
    monkeypatch.setattr(core, "diagnostics_for_run", lambda run, config: [])
    monkeypatch.setattr(
        core,
        "build_report",
        lambda **kwargs: AnalysisReport(title="json-test", environment="test"),
    )

    single = invoke("gate", "--config", str(config_path), "--format", "json", "--report-dir", str(report_dir))
    assert single.exit_code == 0, single.output
    payload = json.loads(single.stdout)
    assert isinstance(payload, dict)
    assert payload["title"] == "json-test"
    assert "Report written" not in single.stdout
    assert (report_dir / "gate.html").is_file()
    assert (report_dir / "gate.json").is_file()

    # Simulate two dataset-size pairs; stdout must be one JSON document (array)
    # and report files must be suffixed per dataset size.
    selected["pairs"] = two_pairs
    multiple = invoke("gate", "--config", str(config_path), "--format", "json", "--report-dir", str(report_dir))
    assert multiple.exit_code == 0, multiple.output
    array = json.loads(multiple.stdout)
    assert isinstance(array, list)
    assert len(array) == 2
    assert all(item["title"] == "json-test" for item in array)
    assert "Report written" not in multiple.stdout
    assert (report_dir / "gate.ds100.html").is_file()
    assert (report_dir / "gate.ds100.json").is_file()


def test_gate_json_failure_keeps_stdout_parseable_and_errors_on_stderr(monkeypatch, tmp_path):
    config_path = tmp_path / "traceimpact.yml"
    config_path.write_text(
        "project: gate-json-failure\n"
        "ci:\n"
        "  baseline: main\n",
        encoding="utf-8",
    )
    run = BenchmarkRun(id="run-1", kind="benchmark")
    comparison = _finding("critical")
    monkeypatch.setattr(core, "open_store", lambda config: _ReportStore())
    monkeypatch.setattr(core, "_perform_comparison", lambda *a, **k: ([(run, comparison)], "main"))
    monkeypatch.setattr(core, "diagnostics_for_run", lambda run, config: [])
    monkeypatch.setattr(
        core,
        "build_report",
        lambda **kwargs: AnalysisReport(title="json-failure", environment="test"),
    )
    monkeypatch.setattr(core, "emit_report", lambda *a, **k: None)

    result = _invoke_separated(
        "gate",
        "--config",
        str(config_path),
        "--format",
        "json",
        "--no-html",
        "--no-json",
        "--no-markdown",
    )
    assert result.exit_code == 10
    payload = json.loads(result.stdout)
    assert isinstance(payload, dict)
    assert payload["title"] == "json-failure"
    assert "Error:" not in result.stdout
    assert "Error: Performance gate failed" in result.stderr
    assert "regression finding(s) caused the failure" in result.stderr
