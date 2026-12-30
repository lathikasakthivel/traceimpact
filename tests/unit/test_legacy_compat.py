"""Compatibility tests for the PlanGuard -> TraceImpact rename."""

from __future__ import annotations

import importlib
import warnings
from pathlib import Path

from traceimpact.cli.main import legacy_main
from traceimpact.cli.helpers import open_store
from traceimpact.config import Config, expand_env, find_config_file, load_config
from traceimpact.legacy import (
    CANONICAL_SUMMARY_MARKER,
    LEGACY_SUMMARY_MARKER,
    comment_markers,
    env_lookup,
)
from traceimpact.models.baseline import Baseline
from traceimpact.storage.sqlite_store import SQLiteStore
from traceimpact.version import __version__


def test_legacy_import_alias_maps_to_canonical_modules():
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        legacy_config = importlib.import_module("planguard.config")
        legacy_main_module = importlib.import_module("planguard.cli.main")
    canonical_config = importlib.import_module("traceimpact.config")
    canonical_main_module = importlib.import_module("traceimpact.cli.main")
    assert legacy_config is canonical_config
    assert legacy_main_module is canonical_main_module
    assert legacy_main_module.cli is canonical_main_module.cli
    assert any("deprecated" in str(item.message).lower() for item in caught)


def test_legacy_cli_entry_point_warns_and_preserves_version(capsys):
    code = legacy_main(["--version"])
    captured = capsys.readouterr()
    assert code == 0
    assert __version__ in captured.out
    assert "planguard" in captured.err.lower()
    assert "deprecated" in captured.err.lower()


def test_find_config_prefers_canonical_over_legacy(tmp_path: Path, monkeypatch):
    (tmp_path / "traceimpact.yml").write_text("project: canonical\n", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "planguard.yml").write_text("project: legacy\n", encoding="utf-8")
    monkeypatch.chdir(nested)
    found = find_config_file()
    assert found is not None
    assert found.resolve() == (tmp_path / "traceimpact.yml").resolve()
    config = load_config()
    assert config.project == "canonical"
    assert config.legacy_config is False


def test_legacy_config_is_discovered_when_no_canonical_exists(tmp_path: Path, monkeypatch):
    (tmp_path / "planguard.yml").write_text("project: legacy-app\n", encoding="utf-8")
    nested = tmp_path / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)
    found = find_config_file()
    assert found is not None
    assert found.name == "planguard.yml"
    config = load_config()
    assert config.project == "legacy-app"
    assert config.legacy_config is True


def test_legacy_env_aliases_and_precedence(monkeypatch):
    for name in (
        "TRACEIMPACT_DATABASE_URL",
        "PLANGUARD_DATABASE_URL",
        "OTHER_PLANGUARD_VAR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PLANGUARD_DATABASE_URL", "postgresql://legacy@localhost/db")
    assert env_lookup("TRACEIMPACT_DATABASE_URL") == "postgresql://legacy@localhost/db"
    assert Config().database_url() == "postgresql://legacy@localhost/db"
    assert expand_env("${TRACEIMPACT_DATABASE_URL:-fallback}") == "postgresql://legacy@localhost/db"
    assert expand_env("${PLANGUARD_DATABASE_URL}") == "postgresql://legacy@localhost/db"

    monkeypatch.setenv("TRACEIMPACT_DATABASE_URL", "postgresql://canonical@localhost/db")
    assert env_lookup("PLANGUARD_DATABASE_URL") == "postgresql://canonical@localhost/db"
    assert Config().database_url() == "postgresql://canonical@localhost/db"


def test_legacy_config_template_env_expands_canonical_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TRACEIMPACT_DATABASE_URL", "postgresql://new@localhost/db")
    monkeypatch.delenv("PLANGUARD_DATABASE_URL", raising=False)
    path = tmp_path / "planguard.yml"
    path.write_text(
        "project: old\n"
        "database:\n"
        "  url: ${PLANGUARD_DATABASE_URL:-postgresql://fallback/db}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.database.url == "postgresql://new@localhost/db"
    assert config.legacy_config is True


def test_metadata_path_falls_back_to_legacy_state_when_canonical_absent(tmp_path: Path):
    config = Config()
    config.project_root = str(tmp_path)
    legacy_dir = tmp_path / ".planguard"
    legacy_dir.mkdir()
    legacy_db = legacy_dir / "planguard.db"
    store = SQLiteStore(legacy_db)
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

    assert config.metadata_path() == legacy_db
    with open_store(config) as store:
        assert [b.label for b in store.list_baselines()] == ["main"]

    canonical_dir = tmp_path / ".traceimpact"
    canonical_dir.mkdir()
    canonical_db = canonical_dir / "traceimpact.db"
    SQLiteStore(canonical_db).close()
    assert config.metadata_path() == canonical_db


def test_explicit_legacy_metadata_path_is_respected(tmp_path: Path):
    config = Config(metadata={"path": ".planguard/planguard.db"})
    config.project_root = str(tmp_path)
    assert config.metadata_path() == tmp_path / ".planguard" / "planguard.db"


def test_legacy_qid_tags_are_read_and_upgraded():
    from traceimpact.code_attribution.mapper import strip_qid, tag_sql
    from traceimpact.sql.parser import extract_comment_qid

    assert extract_comment_qid("/* planguard:qid=orders */ SELECT 1") == "orders"
    assert extract_comment_qid("/* traceimpact:qid=orders */ SELECT 1") == "orders"
    upgraded = tag_sql("/* planguard:qid=old */\nSELECT 1", "new")
    assert upgraded.startswith("/* traceimpact:qid=new */")
    assert "planguard:qid" not in upgraded
    assert strip_qid("/* planguard:qid=old */\nSELECT 1") == "SELECT 1"


def test_summary_comment_marker_updates_legacy_comments():
    assert CANONICAL_SUMMARY_MARKER == "<!-- traceimpact:summary -->"
    assert LEGACY_SUMMARY_MARKER in comment_markers(CANONICAL_SUMMARY_MARKER)
