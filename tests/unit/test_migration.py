"""Tests for idempotent, non-destructive PlanGuard -> TraceImpact migration."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from traceimpact.cli.helpers import open_store
from traceimpact.cli.main import cli
from traceimpact.config import load_config
from traceimpact.migration import migrate_legacy
from traceimpact.models.baseline import Baseline
from traceimpact.storage.sqlite_store import SQLiteStore


def _legacy_project(tmp_path: Path):
    legacy_config = tmp_path / "planguard.yml"
    legacy_config.write_text(
        "# PlanGuard configuration — https://github.com/planguard/planguard\n"
        "project: legacy-shop\n"
        "database:\n"
        "  url: ${PLANGUARD_DATABASE_URL:-postgresql://postgres@localhost:5432/planguard_demo}\n"
        "metadata:\n"
        "  path: .planguard/planguard.db\n"
        "ci:\n"
        "  report: planguard-report.html\n"
        "  json_report: planguard-report.json\n"
        "  markdown_report: planguard-report.md\n",
        encoding="utf-8",
    )
    legacy_dir = tmp_path / ".planguard"
    legacy_dir.mkdir()
    db_path = legacy_dir / "planguard.db"
    store = SQLiteStore(db_path)
    store.save_baseline(
        Baseline(
            id="c" * 16,
            query_fingerprint="fp-legacy",
            query_id="q1",
            query_name="q1",
            sql="SELECT 1",
        ),
        label="main",
    )
    store.close()
    extra = legacy_dir / "notes.txt"
    extra.write_text("legacy notes\n", encoding="utf-8")
    return legacy_config, legacy_dir, db_path, extra


def test_migrate_dry_run_and_apply_preserve_originals(tmp_path: Path):
    legacy_config, legacy_dir, legacy_db, legacy_extra = _legacy_project(tmp_path)
    original_config_bytes = legacy_config.read_bytes()
    original_db_bytes = legacy_db.read_bytes()

    dry = migrate_legacy(tmp_path, dry_run=True)
    assert dry.dry_run is True
    assert dry.changed is False
    assert {a.status for a in dry.actions} == {"would_create", "would_copy"}
    assert not (tmp_path / "traceimpact.yml").exists()
    assert not (tmp_path / ".traceimpact").exists()

    applied = migrate_legacy(tmp_path)
    assert applied.changed is True
    statuses = {a.kind: set() for a in applied.actions}
    for action in applied.actions:
        statuses[action.kind].add(action.status)
    assert statuses["config"] == {"created"}
    assert statuses["state"] == {"copied"}

    new_config = tmp_path / "traceimpact.yml"
    assert new_config.is_file()
    new_text = new_config.read_text(encoding="utf-8")
    assert "# TraceImpact configuration" in new_text
    assert "${TRACEIMPACT_DATABASE_URL" in new_text
    assert "postgresql://postgres@localhost:5432/planguard_demo" in new_text
    assert "traceimpact-report.html" in new_text
    assert "https://github.com/lathikasakthivel/traceimpact" in new_text
    assert "OWNER" not in new_text
    assert "github.com/traceimpact/traceimpact" not in new_text
    assert "planguard-report" not in new_text
    assert ".planguard/planguard.db" not in new_text
    assert ".traceimpact/traceimpact.db" in new_text
    assert legacy_config.read_bytes() == original_config_bytes
    assert legacy_db.read_bytes() == original_db_bytes
    assert legacy_extra.read_text(encoding="utf-8") == "legacy notes\n"

    new_db = tmp_path / ".traceimpact" / "traceimpact.db"
    assert new_db.is_file()
    assert new_db.read_bytes() == original_db_bytes
    assert (tmp_path / ".traceimpact" / "notes.txt").read_text(encoding="utf-8") == "legacy notes\n"

    config = load_config(tmp_path / "traceimpact.yml")
    assert config.legacy_config is False
    assert config.metadata_path() == new_db
    with open_store(config) as store:
        assert [b.label for b in store.list_baselines()] == ["main"]


def test_migrate_is_idempotent_and_never_overwrites(tmp_path: Path):
    _legacy_project(tmp_path)
    first = migrate_legacy(tmp_path)
    assert first.changed is True

    canonical_config = tmp_path / "traceimpact.yml"
    canonical_config.write_text(
        canonical_config.read_text(encoding="utf-8") + "# local edit\n", encoding="utf-8"
    )
    copied_notes = tmp_path / ".traceimpact" / "notes.txt"
    copied_notes.write_text("edited after migration\n", encoding="utf-8")

    second = migrate_legacy(tmp_path)
    assert second.changed is False
    assert all(action.status == "kept" for action in second.actions)
    assert canonical_config.read_text(encoding="utf-8").endswith("# local edit\n")
    assert copied_notes.read_text(encoding="utf-8") == "edited after migration\n"


def test_migrate_does_not_overwrite_existing_canonical_config(tmp_path: Path):
    legacy_config, _, _, _ = _legacy_project(tmp_path)
    canonical = tmp_path / "traceimpact.yml"
    canonical.write_text("project: already-traceimpact\n", encoding="utf-8")
    report = migrate_legacy(tmp_path)
    config_actions = [a for a in report.actions if a.kind == "config"]
    assert config_actions and config_actions[0].status == "kept"
    assert config_actions[0].source == str(legacy_config.resolve())
    assert canonical.read_text(encoding="utf-8") == "project: already-traceimpact\n"


def test_migrate_no_legacy_files_is_noop(tmp_path: Path):
    report = migrate_legacy(tmp_path)
    assert report.actions == []
    assert report.changed is False


def test_migrate_cli_json_and_human_output(tmp_path: Path):
    _legacy_project(tmp_path)
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()

    dry = runner.invoke(cli, ["migrate", "--dir", str(tmp_path), "--dry-run", "--json"])
    assert dry.exit_code == 0, dry.output
    payload = json.loads(dry.output)
    assert payload["dry_run"] is True
    assert payload["changed"] is False
    assert payload["actions"]

    real = runner.invoke(cli, ["migrate", "--dir", str(tmp_path)])
    assert real.exit_code == 0, real.output
    assert "Migration complete" in real.output

    again = runner.invoke(cli, ["migrate", "--dir", str(tmp_path)])
    assert again.exit_code == 0, again.output
    assert "Nothing changed" in again.output

    empty = runner.invoke(cli, ["migrate", "--dir", str(tmp_path / "missing")])
    assert empty.exit_code == 2
