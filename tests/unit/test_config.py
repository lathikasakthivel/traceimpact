"""Tests for configuration loading, validation and environment expansion."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from traceimpact.config import (
    Config,
    default_config_yaml,
    expand_env,
    find_config_file,
    load_config,
)
from traceimpact.errors import ConfigurationError


def test_expand_env_handles_values_defaults_and_missing(monkeypatch):
    monkeypatch.setenv("PG_URL", "postgresql://u@h/db")
    monkeypatch.delenv("MISSING_VAR", raising=False)

    assert expand_env("${PG_URL}") == "postgresql://u@h/db"
    assert expand_env("${MISSING_VAR:-fallback}") == "fallback"
    assert expand_env("${MISSING_VAR}") == ""
    assert expand_env({"a": ["${PG_URL}", 1, None]}) == {"a": ["postgresql://u@h/db", 1, None]}
    assert expand_env(42) == 42


def test_defaults_are_sane():
    config = Config()
    assert config.project == "traceimpact"
    assert config.metadata.store == "sqlite"
    assert config.benchmarks.setup_target is False
    assert config.benchmarks.iterations == 20
    assert config.isolation.mode == "scratch"
    assert config.thresholds.gate_fail_on == "warning"
    assert config.thresholds.min_latency_delta_ms == 1.0
    assert config.ci.fail_on is None  # unset -> gate falls back to thresholds.gate_fail_on
    assert config.code.languages == ["python"]


def test_default_config_yaml_is_valid_and_loadable(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
    (tmp_path / "traceimpact.yml").write_text(default_config_yaml(), encoding="utf-8")

    config = load_config(tmp_path / "traceimpact.yml")

    assert config.project == "my-app"
    assert config.database.url == "postgresql://postgres:postgres@localhost:5432/postgres"
    assert config.benchmarks.queries == ["queries/**/*.sql"]
    assert config.source_path == str((tmp_path / "traceimpact.yml").resolve())
    assert config.project_root == str(tmp_path.resolve())


def test_load_config_without_file_returns_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = load_config()
    assert config.project == "traceimpact"
    assert config.project_root == str(tmp_path.resolve())


def test_load_config_required_raises_when_missing(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigurationError, match="No traceimpact.yml found"):
        load_config(required=True)


def test_load_config_missing_explicit_path_raises(tmp_path: Path):
    with pytest.raises(ConfigurationError, match="Configuration file not found"):
        load_config(tmp_path / "nope.yml")


def test_load_config_invalid_yaml_raises(tmp_path: Path):
    path = tmp_path / "traceimpact.yml"
    path.write_text("project: [unclosed", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid YAML"):
        load_config(path)


def test_load_config_non_mapping_raises(tmp_path: Path):
    path = tmp_path / "traceimpact.yml"
    path.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="must be a mapping"):
        load_config(path)


def test_load_config_invalid_field_raises(tmp_path: Path):
    path = tmp_path / "traceimpact.yml"
    path.write_text("benchmarks:\n  iterations: not-a-number\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid configuration"):
        load_config(path)


def test_load_config_rejects_unknown_keys(tmp_path: Path):
    top_level = tmp_path / "top.yml"
    top_level.write_text("project: x\nthresholds_typo:\n  latency_pct: 10\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid configuration"):
        load_config(top_level)

    nested = tmp_path / "nested.yml"
    nested.write_text("thresholds:\n  latency: 10\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="Invalid configuration"):
        load_config(nested)


def test_ci_fail_on_is_optional(tmp_path: Path):
    path = tmp_path / "traceimpact.yml"
    path.write_text("ci:\n  fail_on: warning\n  baseline: main\n", encoding="utf-8")
    config = load_config(path)
    assert config.ci.fail_on == "warning"

    path.write_text("ci:\n  baseline: main\n", encoding="utf-8")
    config = load_config(path)
    assert config.ci.fail_on is None


def test_load_config_expands_env(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("TEST_DB_URL", "postgresql://env@localhost/envdb")
    path = tmp_path / "traceimpact.yml"
    path.write_text(
        yaml.safe_dump(
            {
                "project": "env-app",
                "database": {"url": "${TEST_DB_URL}"},
                "benchmarks": {
                    "migrations_exclude": ["003_*.sql"],
                    "setup_target": True,
                    "dataset_sizes": [1000, 5000],
                },
            }
        ),
        encoding="utf-8",
    )
    config = load_config(path)
    assert config.project == "env-app"
    assert config.database.url == "postgresql://env@localhost/envdb"
    assert config.benchmarks.migrations_exclude == ["003_*.sql"]
    assert config.benchmarks.setup_target is True
    assert config.benchmarks.dataset_sizes == [1000, 5000]


def test_find_config_file_walks_up_parents(tmp_path: Path, monkeypatch):
    (tmp_path / "traceimpact.yml").write_text("project: root\n", encoding="utf-8")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    found = find_config_file()
    assert found is not None
    assert found.resolve() == (tmp_path / "traceimpact.yml").resolve()


def test_config_hash_ignores_database_url_but_not_other_settings():
    a = Config(database={"url": "postgresql://one/db"})
    b = Config(database={"url": "postgresql://two/other"})
    assert a.config_hash() == b.config_hash()

    c = Config()
    c.benchmarks.iterations = 5
    assert c.config_hash() != a.config_hash()


def test_database_url_precedence(monkeypatch):
    monkeypatch.setenv("TRACEIMPACT_DATABASE_URL", "postgresql://env/pg")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fallback/pg")
    config = Config(database={"url": "postgresql://cfg/pg"})
    assert config.database_url("postgresql://override/pg") == "postgresql://override/pg"
    assert config.database_url() == "postgresql://cfg/pg"

    config_no_url = Config()
    assert config_no_url.database_url() == "postgresql://env/pg"
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL")
    assert config_no_url.database_url() == "postgresql://fallback/pg"


def test_resolved_path_uses_project_root(tmp_path: Path):
    config = Config()
    config.project_root = str(tmp_path)
    assert config.resolved_path("queries/a.sql") == tmp_path / "queries" / "a.sql"
    absolute = tmp_path / "other" / "b.sql"
    assert config.resolved_path(absolute) == absolute
