"""Tests for Stage 3 CLI commands: drift, impact compose, composed verify, versions."""

from __future__ import annotations

import importlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from rich.console import Console

from traceimpact.cli import helpers as helpers_module
from traceimpact.cli.commands import drift as drift_module
from traceimpact.cli.commands import impact as impact_module
from traceimpact.cli.commands import verify as verify_module
from traceimpact.cli.main import cli
from traceimpact.models.impact import (
    CompositionMember,
    CompositionResult,
    FixCandidate,
    ImpactRecord,
    LockProbeResult,
    LockRisk,
    SchemaDriftItem,
    SchemaDriftReport,
    VerificationResult,
)
from traceimpact.storage.sqlite_store import SQLiteStore
from traceimpact.version import __version__

QUERIES = "-- name: q1\nSELECT * FROM orders WHERE status = 'paid';\n"


class _ConsoleCapture:
    def __init__(self) -> None:
        self.buffer = io.StringIO()
        self.console = Console(
            file=self.buffer,
            width=220,
            force_terminal=False,
            color_system=None,
            legacy_windows=False,
        )

    def text(self) -> str:
        return self.buffer.getvalue()

    def clear(self) -> None:
        self.buffer.seek(0)
        self.buffer.truncate(0)


@pytest.fixture
def capture_console(monkeypatch):
    """Redirect Rich console output (module-level Console objects) to a buffer."""
    cap = _ConsoleCapture()
    main_module = importlib.import_module("traceimpact.cli.main")
    for module in (helpers_module, drift_module, impact_module, verify_module, main_module):
        if hasattr(module, "console"):
            monkeypatch.setattr(module, "console", cap.console)
    yield cap


def _project(tmp_path: Path, *, mode: str = "scratch") -> Path:
    root = tmp_path / "proj"
    (root / "migrations").mkdir(parents=True)
    (root / "migrations" / "001_initial.sql").write_text(
        "CREATE TABLE orders (id integer PRIMARY KEY, status text, total integer);\n",
        encoding="utf-8",
    )
    (root / "queries.sql").write_text(QUERIES, encoding="utf-8")
    (root / "traceimpact.yml").write_text(
        "project: stage3-cli\n"
        "database:\n"
        "  url: postgresql://postgres@localhost:5432/stage3_db\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  migrations_dir: migrations\n"
        "  iterations: 4\n"
        "  warmup: 0\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        f"  mode: {mode}\n"
        "ci:\n"
        "  baseline: main\n",
        encoding="utf-8",
    )
    return root


def _seed_candidates(root: Path, candidates: list[FixCandidate]) -> None:
    store = SQLiteStore(root / ".traceimpact" / "traceimpact.db")
    try:
        store.save_impact(
            ImpactRecord(
                id="impact-cli",
                project="stage3-cli",
                affected_queries=[],
                fix_candidates=candidates,
            )
        )
    finally:
        store.close()


def _drift_report(*, drifted: bool) -> SchemaDriftReport:
    items = []
    if drifted:
        items = [
            SchemaDriftItem(
                operation="column_type_changed",
                direction="different",
                table="orders",
                column="status",
                expected="text",
                actual="integer",
                risk="high",
                reason="Column 'orders.status' type differs: expected 'text', found 'integer'.",
            ),
            SchemaDriftItem(
                operation="index_dropped",
                direction="missing_in_live",
                table="orders",
                index="idx_orders_status",
                expected="CREATE INDEX idx_orders_status ON orders (status);",
                risk="medium",
                reason="Index 'idx_orders_status' on 'orders' is defined by migrations but missing in the target schema.",
            ),
        ]
    return SchemaDriftReport(
        id="drift-cli" if drifted else "drift-ok",
        project="stage3-cli",
        migrations_dir="migrations",
        migrations_schema_version="mig123",
        live_schema_version="live456",
        live_database="postgresql://postgres:***@localhost:5432/stage3_db",
        server_version="16.11",
        drifted=drifted,
        items=items,
        expected_tables=["orders"],
        live_tables=["orders"],
        counts={"items": len(items)},
        summary=(
            "Schema drift detected: 2 difference(s) between migrations and target."
            if drifted
            else "No schema drift: 1 expected table(s) match the target database."
        ),
        notes=["Compared migrations with the live target database (read-only catalog queries)."],
    )


# ---------------------------------------------------------------------------
# Versions and command surface
# ---------------------------------------------------------------------------


def test_version_is_stage3_and_help_lists_new_commands():
    assert __version__ == "0.5.1"
    runner = CliRunner()
    version = runner.invoke(cli, ["--version"])
    assert version.exit_code == 0
    assert "0.5.1" in version.output

    help_result = runner.invoke(cli, ["--help"])
    assert help_result.exit_code == 0
    for command in ("drift", "impact", "verify"):
        assert command in help_result.output

    impact_help = runner.invoke(cli, ["impact", "--help"])
    assert impact_help.exit_code == 0
    assert "compose" in impact_help.output

    drift_help = runner.invoke(cli, ["drift", "--help"])
    assert drift_help.exit_code == 0
    for option in ("--replay", "--no-fail", "--schema", "--migration", "--db"):
        assert option in drift_help.output

    verify_help = runner.invoke(cli, ["verify", "--help"])
    assert verify_help.exit_code == 0
    for option in ("--candidate", "--no-lock-probe", "--concurrency", "--write-sql"):
        assert option in verify_help.output


def test_python_m_traceimpact_version():
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-m", "traceimpact", "--version"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "traceimpact, version 0.5.1"


# ---------------------------------------------------------------------------
# traceimpact drift
# ---------------------------------------------------------------------------


def test_drift_in_sync_terminal_output(tmp_path, monkeypatch, capture_console):
    root = _project(tmp_path)
    calls = []

    def fake_detect(config, **kwargs):
        calls.append(kwargs)
        return _drift_report(drifted=False)

    monkeypatch.setattr(drift_module, "detect_schema_drift", fake_detect)
    runner = CliRunner()
    result = runner.invoke(cli, ["drift", "--config", str(root / "traceimpact.yml")])
    assert result.exit_code == 0, result.output
    out = result.output + capture_console.text()
    assert "in sync" in out
    assert "No schema drift" in out
    assert "target: postgresql://postgres:***@localhost:5432/stage3_db" in out
    assert calls == [
        {
            "dsn_override": None,
            "migration_files_explicit": None,
            "schemas": None,
            "replay": False,
        }
    ]


def test_drift_detected_exits_10_and_no_fail_returns_0(tmp_path, monkeypatch, capture_console):
    root = _project(tmp_path)
    monkeypatch.setattr(drift_module, "detect_schema_drift", lambda config, **kwargs: _drift_report(drifted=True))
    runner = CliRunner()
    failed = runner.invoke(cli, ["drift", "--config", str(root / "traceimpact.yml")])
    assert failed.exit_code == 10, failed.output
    out = failed.output + capture_console.text()
    assert "drift detected" in out
    assert "different" in out
    assert "orders.status" in out
    assert "index idx_orders_status on orders" in out
    assert "Schema drift detected: 2 difference(s)" in out

    capture_console.clear()
    relaxed = runner.invoke(
        cli, ["drift", "--config", str(root / "traceimpact.yml"), "--no-fail"]
    )
    assert relaxed.exit_code == 0, relaxed.output
    assert "drift detected" in relaxed.output + capture_console.text()


def test_drift_json_output_file_and_forwarded_options(tmp_path, monkeypatch, capture_console):
    root = _project(tmp_path)
    calls = []
    report = _drift_report(drifted=True)

    def fake_detect(config, **kwargs):
        calls.append((config.project, kwargs))
        return report

    monkeypatch.setattr(drift_module, "detect_schema_drift", fake_detect)
    out_file = tmp_path / "reports" / "drift.json"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "drift",
            "--config",
            str(root / "traceimpact.yml"),
            "--db",
            "postgresql://override@localhost/other",
            "--migration",
            "migrations/001_initial.sql",
            "--migration",
            "extra.sql",
            "--schema",
            "public",
            "--schema",
            "audit",
            "--replay",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 10, result.output
    assert out_file.is_file()
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["drifted"] is True
    assert payload["id"] == "drift-cli"
    assert [item["operation"] for item in payload["items"]] == ["column_type_changed", "index_dropped"]
    assert payload["metadata"] == {}
    assert calls == [
        (
            "stage3-cli",
            {
                "dsn_override": "postgresql://override@localhost/other",
                "migration_files_explicit": ["migrations/001_initial.sql", "extra.sql"],
                "schemas": ["public", "audit"],
                "replay": True,
            },
        )
    ]
    assert "Drift report written to" in result.output + capture_console.text()


def test_drift_json_stdout_with_no_fail(tmp_path, monkeypatch):
    root = _project(tmp_path)
    monkeypatch.setattr(drift_module, "detect_schema_drift", lambda config, **kwargs: _drift_report(drifted=False))
    runner = CliRunner()
    result = runner.invoke(
        cli, ["drift", "--config", str(root / "traceimpact.yml"), "--format", "json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["drifted"] is False
    assert payload["summary"].startswith("No schema drift")


def test_drift_reports_missing_setup_errors(tmp_path, capture_console):
    # No migrations directory configured: the real implementation raises a
    # BenchmarkError handled by the CLI with exit code 6.
    root = tmp_path / "empty-proj"
    root.mkdir()
    (root / "traceimpact.yml").write_text(
        "project: empty\n"
        "database:\n"
        "  url: postgresql://postgres@localhost:5432/empty_db\n"
        "  adapter: postgres\n"
        "metadata:\n"
        "  path: .traceimpact/traceimpact.db\n"
        "benchmarks:\n"
        "  queries:\n"
        "    - queries.sql\n"
        "  dataset_sizes: []\n"
        "isolation:\n"
        "  mode: scratch\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(cli, ["drift", "--config", str(root / "traceimpact.yml")])
    assert result.exit_code == 6, result.output
    assert "No migration files found" in result.output + capture_console.text()


# ---------------------------------------------------------------------------
# traceimpact impact compose
# ---------------------------------------------------------------------------


def test_impact_compose_compatible_json_and_terminal(tmp_path, capture_console):
    root = _project(tmp_path)
    _seed_candidates(
        root,
        [
            FixCandidate(
                id="c1",
                kind="restore_index",
                title="Restore status index",
                sql="CREATE INDEX idx_orders_status ON orders (status);",
                target_queries=["q1"],
            ),
            FixCandidate(
                id="c2",
                kind="create_index",
                title="Duplicate index under IF NOT EXISTS",
                sql="CREATE INDEX IF NOT EXISTS idx_orders_status ON orders (status);",
                target_queries=["q1"],
            ),
            FixCandidate(
                id="c3",
                kind="analyze",
                title="Refresh statistics",
                sql="ANALYZE orders;",
                target_queries=["q1"],
            ),
        ],
    )
    runner = CliRunner()
    out_file = tmp_path / "compose.json"
    result = runner.invoke(
        cli,
        [
            "impact",
            "compose",
            "c1",
            "c2",
            "c3",
            "--config",
            str(root / "traceimpact.yml"),
            "--json",
            "-o",
            str(out_file),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["compatible"] is True
    assert payload["combined_sql"] == (
        "CREATE INDEX idx_orders_status ON orders (status);\nANALYZE orders;\n"
    )
    assert payload["redundant_members"] == ["c2"]
    assert [m["candidate_id"] for m in payload["members"]] == ["c1", "c2", "c3"]
    assert {issue["kind"] for issue in payload["issues"]} == {"duplicate_index"}
    assert payload["target_queries"] == ["q1"]
    assert "Composition written to" in result.output + capture_console.text()
    capture_console.clear()

    terminal = runner.invoke(
        cli,
        ["impact", "compose", "c1", "c3", "--config", str(root / "traceimpact.yml")],
    )
    assert terminal.exit_code == 0, terminal.output
    terminal_out = terminal.output + capture_console.text()
    assert "Fix composition" in terminal_out
    assert "compatible" in terminal_out
    assert "CREATE INDEX idx_orders_status ON orders (status);" in terminal_out
    assert "ANALYZE orders;" in terminal_out
    assert "redundant" not in terminal_out


def test_impact_compose_incompatible_exits_10(tmp_path, capture_console):
    root = _project(tmp_path)
    _seed_candidates(
        root,
        [
            FixCandidate(
                id="x1",
                kind="create_index",
                title="Plain index",
                sql="CREATE INDEX idx_conflict ON orders (status);",
            ),
            FixCandidate(
                id="x2",
                kind="create_index",
                title="Unique index same name",
                sql="CREATE UNIQUE INDEX idx_conflict ON orders (status);",
            ),
        ],
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["impact", "compose", "x1", "x2", "--config", str(root / "traceimpact.yml")],
    )
    assert result.exit_code == 10, result.output
    out = result.output + capture_console.text()
    assert "incompatible" in out
    assert "conflict" in out
    assert "cannot be composed" in out


def test_impact_compose_missing_candidate_is_storage_error(tmp_path, capture_console):
    root = _project(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["impact", "compose", "does-not-exist", "--config", str(root / "traceimpact.yml")],
    )
    assert result.exit_code == 8, result.output
    assert "Fix candidate 'does-not-exist' not found" in result.output + capture_console.text()


# ---------------------------------------------------------------------------
# traceimpact verify --candidate composition
# ---------------------------------------------------------------------------


def _verification_result(*, verdict: str = "resolved") -> VerificationResult:
    return VerificationResult(
        id="verif-composed",
        project="stage3-cli",
        verdict=verdict,
        resolved=verdict == "resolved",
        summary="Composed fix resolved 1 regression.",
        fix_title="Composed fix (2 candidate(s))",
        fix_sql="CREATE INDEX idx_orders_status ON orders (status);\nANALYZE orders;",
        fix_candidate_ids=["c1", "c3"],
        composition=CompositionResult(
            id="composition-abc123def456",
            compatible=True,
            combined_sql="CREATE INDEX idx_orders_status ON orders (status);\nANALYZE orders;\n",
            members=[
                CompositionMember(candidate_id="c1", kind="restore_index", title="Restore status index"),
                CompositionMember(candidate_id="c3", kind="analyze", title="Refresh statistics"),
            ],
            target_queries=["q1"],
        ),
        lock_risks=[
            LockRisk(
                operation="create_index",
                table="orders",
                index="idx_orders_status",
                lock_mode="SHARE",
                blocks=["writes"],
                rewrite=False,
                risk="medium",
                recommendation="Use CREATE INDEX CONCURRENTLY outside a transaction.",
            )
        ],
        lock_probe=LockProbeResult(
            measured=True,
            contended=["CREATE INDEX idx_orders_status ON orders (status) waited on a concurrent writer."],
            notes=["Probe held a ROW EXCLUSIVE lock for 200 ms."],
        ),
        tradeoffs=["Write cost increased 10.0% (10.0 ms -> 11.0 ms per write)."],
    )


def test_cli_verify_repeated_candidate_composes_and_renders(tmp_path, monkeypatch, capture_console):
    root = _project(tmp_path)
    _seed_candidates(
        root,
        [
            FixCandidate(
                id="c1",
                kind="restore_index",
                title="Restore status index",
                sql="CREATE INDEX idx_orders_status ON orders (status);",
                target_queries=["q1"],
            ),
            FixCandidate(
                id="c3",
                kind="analyze",
                title="Refresh statistics",
                sql="ANALYZE orders;",
                target_queries=["q1"],
            ),
        ],
    )
    calls = []

    def fake_verify_fix(config, queries, **kwargs):
        calls.append(([q.id for q in queries], kwargs))
        return _verification_result()

    monkeypatch.setattr("traceimpact.cli.commands.verify.verify_fix", fake_verify_fix)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "verify",
            "--config",
            str(root / "traceimpact.yml"),
            "--candidate",
            "c1",
            "--candidate",
            "c3",
            "--concurrency",
            "4",
            "--no-lock-probe",
            "--write-sql",
            "INSERT INTO orders (id) VALUES (1)",
            "--write-iterations",
            "3",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0][0] == ["q1"]
    kwargs = calls[0][1]
    assert kwargs["fix_candidate_ids"] == ["c1", "c3"]
    assert kwargs["lock_probe"] is False
    assert kwargs["concurrency"] == 4
    assert kwargs["write_sql"] == "INSERT INTO orders (id) VALUES (1)"
    assert kwargs["write_iterations"] == 3
    assert kwargs["persist"] is True
    out = result.output + capture_console.text()
    assert "Composed fix" in out
    assert "composition-abc123def456" in out
    assert "compatible" in out
    assert "composed candidates: c1, c3" in out
    assert "DDL lock / rewrite risk" in out or "Lock risk" in out
    assert "SHARE" in out
    assert "DDL lock probe" in out
    assert "contended:" in out
    assert "ROW EXCLUSIVE" in out
    assert "Trade-offs" in out
    assert "Write cost increased 10.0%" in out


def test_cli_verify_composed_json_and_exit_code_on_failure(tmp_path, monkeypatch):
    root = _project(tmp_path)
    _seed_candidates(
        root,
        [
            FixCandidate(
                id="c1",
                kind="restore_index",
                title="Restore status index",
                sql="CREATE INDEX idx_orders_status ON orders (status);",
            ),
            FixCandidate(
                id="c3",
                kind="analyze",
                title="Refresh statistics",
                sql="ANALYZE orders;",
            ),
        ],
    )
    monkeypatch.setattr(
        "traceimpact.cli.commands.verify.verify_fix",
        lambda config, queries, **kwargs: _verification_result(verdict="not_resolved"),
    )
    out_file = tmp_path / "verify.json"
    runner = CliRunner()
    failed = runner.invoke(
        cli,
        [
            "verify",
            "--config",
            str(root / "traceimpact.yml"),
            "--candidate",
            "c1",
            "--candidate",
            "c3",
            "--format",
            "json",
            "-o",
            str(out_file),
        ],
    )
    assert failed.exit_code == 10, failed.output
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["verdict"] == "not_resolved"
    assert payload["fix_candidate_ids"] == ["c1", "c3"]
    assert payload["composition"]["compatible"] is True
    assert payload["lock_probe"]["measured"] is True
    assert payload["tradeoffs"]


def test_cli_verify_missing_second_candidate_exits_8(tmp_path, capture_console):
    root = _project(tmp_path)
    _seed_candidates(
        root,
        [
            FixCandidate(
                id="c1",
                kind="restore_index",
                title="Restore status index",
                sql="CREATE INDEX idx_orders_status ON orders (status);",
            )
        ],
    )
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "verify",
            "--config",
            str(root / "traceimpact.yml"),
            "--candidate",
            "c1",
            "--candidate",
            "missing",
        ],
    )
    assert result.exit_code == 8, result.output
    assert "Fix candidate 'missing' not found" in result.output + capture_console.text()
