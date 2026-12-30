"""Tests for zero-friction project/database discovery and config generation."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

from click.testing import CliRunner

from traceimpact.cli.main import cli
from traceimpact.config import load_config, parse_dotenv_text
from traceimpact.discovery import (
    discover_project,
    generate_config_yaml,
    mask_dsn,
    probe_database,
    write_discovered_queries,
)


def _clear_db_env(monkeypatch):
    for name in ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL", "TRACEIMPACT_TEST_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _make_project(tmp_path: Path) -> Path:
    root = tmp_path / "shop-service"
    (root / "migrations").mkdir(parents=True)
    (root / "queries").mkdir()
    (root / "app").mkdir()

    (root / "pyproject.toml").write_text(
        '[project]\nname = "shop-service"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (root / "requirements.txt").write_text(
        "fastapi>=0.110\nsqlalchemy>=2.0\nalembic>=1.13\npsycopg2-binary>=2.9\n", encoding="utf-8"
    )
    (root / "alembic.ini").write_text(
        "[alembic]\nsqlalchemy.url = postgresql+psycopg2://shop:secret@db.internal:5433/shopdb\n",
        encoding="utf-8",
    )
    (root / "migrations" / "001_initial.sql").write_text(
        "CREATE TABLE orders (\n"
        "  id integer PRIMARY KEY,\n"
        "  customer_id integer NOT NULL,\n"
        "  status text NOT NULL,\n"
        "  created_at timestamptz NOT NULL\n"
        ");\n"
        "CREATE INDEX idx_orders_status_created_at ON orders (status, created_at);\n",
        encoding="utf-8",
    )
    (root / "migrations" / "002_regression.sql").write_text(
        "DROP INDEX idx_orders_status_created_at;\n"
        "CREATE INDEX idx_orders_status ON orders (status);\n",
        encoding="utf-8",
    )
    (root / "queries" / "orders.sql").write_text(
        "-- name: order_history\n"
        "-- description: Recent orders for a customer\n"
        "-- params: customer_id=1,50\n"
        "SELECT id, status, created_at FROM orders\n"
        "WHERE customer_id = :customer_id\n"
        "ORDER BY created_at DESC\n"
        "LIMIT 20;\n",
        encoding="utf-8",
    )
    (root / "seed.py").write_text(
        "import psycopg2\n"
        "def seed(dsn):\n"
        "    conn = psycopg2.connect(dsn)\n"
        "    return conn\n",
        encoding="utf-8",
    )
    (root / "app" / "repository.py").write_text(
        textwrap.dedent(
            '''
            def fetch_orders(conn, customer_id):
                return conn.execute(
                    "SELECT id, status FROM orders WHERE customer_id = :customer_id LIMIT 10",
                    {"customer_id": customer_id},
                )

            def cancel_order(conn, order_id):
                return conn.execute(
                    "UPDATE orders SET status = 'cancelled' WHERE id = :order_id",
                    {"order_id": order_id},
                )
            '''
        ),
        encoding="utf-8",
    )
    return root


def test_discover_project_finds_assets_and_frameworks(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    result = discover_project(root)

    assert result.project_name == "shop-service"
    assert {"fastapi", "sqlalchemy", "alembic"} <= set(result.frameworks)
    assert result.migration_dir == root / "migrations"
    assert [p.name for p in result.migration_files] == ["001_initial.sql", "002_regression.sql"]
    # 2 statements in 001 + 2 statements in 002 (create table/index counts as 1 each).
    assert result.schema_change_count >= 4
    assert [p.name for p in result.query_files] == ["orders.sql"]
    assert result.query_count == 1
    assert result.seed_script == root / "seed.py"
    assert len(result.embedded_queries) == 2
    assert any("SELECT id, status FROM orders" in (q.sql or "") for q in result.embedded_queries)

    sources = [c.source for c in result.database_candidates]
    assert "alembic.ini" in sources
    candidate = result.database_candidates[0]
    assert candidate.url == "postgresql://shop:secret@db.internal:5433/shopdb"
    # Passwords are masked in serialized / display values.
    assert "secret" not in candidate.redacted
    assert "secret" not in json.dumps(result.to_dict())
    assert result.suggested_config_value == candidate.url


def test_discovery_prefers_env_dotenv_and_config_urls(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".env").write_text(
        "DATABASE_URL=postgresql://dotenv_user:dotenv_pw@localhost:5432/dotenv_db\n",
        encoding="utf-8",
    )
    (root / "traceimpact.yml").write_text(
        "project: p\ndatabase:\n  url: ${SHOP_DB:-postgresql://cfg:cfg_pw@localhost:5432/cfg_db}\n",
        encoding="utf-8",
    )
    (root / "docker-compose.yml").write_text(
        "services:\n  db:\n    image: postgres:16\n    environment:\n"
        "      POSTGRES_DB: compose_db\n      POSTGRES_USER: compose_user\n"
        "      POSTGRES_PASSWORD: compose_pw\n    ports:\n      - '5544:5432'\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("TRACEIMPACT_DATABASE_URL", "postgresql://env:env_pw@localhost:5432/env_db")
    result = discover_project(root)
    sources = [c.source for c in result.database_candidates]
    assert sources[0] == "environment:TRACEIMPACT_DATABASE_URL"
    assert "dotenv:.env:DATABASE_URL" in sources
    assert "config:traceimpact.yml" in sources
    assert "docker-compose" in sources
    assert result.database_candidates[0].config_value == "${TRACEIMPACT_DATABASE_URL}"
    # env wins, then existing config, then .env, then compose
    by_source = {c.source: c for c in result.database_candidates}
    assert by_source["config:traceimpact.yml"].url == "postgresql://cfg:cfg_pw@localhost:5432/cfg_db"
    assert by_source["config:traceimpact.yml"].config_value.startswith("${SHOP_DB:-")
    assert by_source["dotenv:.env:DATABASE_URL"].url.endswith("/dotenv_db")
    compose = by_source["docker-compose"]
    assert compose.url == "postgresql://compose_user:compose_pw@localhost:5544/compose_db"

    # ignore_config_url is used by `init --force` so stale config URLs are not re-imported.
    refreshed = discover_project(root, ignore_config_url=True)
    assert "config:traceimpact.yml" not in {c.source for c in refreshed.database_candidates}


def test_discovery_parses_django_settings_and_ignores_placeholders(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = tmp_path / "django-app"
    settings_dir = root / "config" / "settings"
    settings_dir.mkdir(parents=True)
    (root / "manage.py").write_text("#!/usr/bin/env python\n", encoding="utf-8")
    (settings_dir / "prod.py").write_text(
        "DATABASES = {\n"
        "  'default': {\n"
        "    'ENGINE': 'django.db.backends.postgresql',\n"
        "    'NAME': 'appdb',\n"
        "    'USER': 'app',\n"
        "    'PASSWORD': 'p@ss',\n"
        "    'HOST': 'db',\n"
        "    'PORT': '5432',\n"
        "  }\n}\n",
        encoding="utf-8",
    )
    result = discover_project(root)
    assert "django" in result.frameworks
    django = [c for c in result.database_candidates if c.source == "django-settings"]
    assert django and django[0].url.startswith("postgresql://app:")
    assert "p%40ss" in django[0].url

    # Placeholder URLs are never suggested.
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:changeme@localhost/db")
    assert "environment:DATABASE_URL" not in {c.source for c in discover_project(root).database_candidates}


def test_discovery_without_assets_recommends_next_steps(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = tmp_path / "empty"
    root.mkdir()
    result = discover_project(root)
    assert result.query_files == []
    assert result.embedded_queries == []
    assert result.migration_dir is None
    assert result.database_candidates == []
    joined = " ".join(result.recommendations)
    assert "traceimpact init" in joined
    assert "No query files found" in joined
    assert "No PostgreSQL URL found" in joined


def test_discovery_handles_broken_query_files_with_warning(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = tmp_path / "broken"
    (root / "queries").mkdir(parents=True)
    (root / "queries" / "bad.sql").write_text("-- name: x\nSELECT FROM WHERE;\n", encoding="utf-8")
    result = discover_project(root)
    # Either parsed as a query or warned about; discovery must not raise.
    assert result.query_files == [root / "queries" / "bad.sql"]
    assert isinstance(result.warnings, list)


def test_generate_config_yaml_roundtrips_through_load_config(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    discovery = discover_project(root)
    yaml_text = generate_config_yaml(discovery)

    assert "project: shop-service" in yaml_text
    assert "migrations_dir: migrations" in yaml_text
    assert "seed_script: seed.py" in yaml_text
    assert "alembic" not in yaml_text  # comments are not emitted for URL sources
    assert "postgresql://shop:secret@db.internal:5433/shopdb" in yaml_text

    config_path = root / "traceimpact.yml"
    config_path.write_text(yaml_text, encoding="utf-8")
    config = load_config(str(config_path))
    assert config.project == "shop-service"
    assert config.benchmarks.queries == ["queries/orders.sql"]
    assert config.benchmarks.migrations_dir == "migrations"
    assert config.benchmarks.seed_script == "seed.py"
    assert config.database_url() == "postgresql://shop:secret@db.internal:5433/shopdb"
    assert config.ci.changed_queries_only is True
    assert config.ci.provider == "auto"


def test_generate_config_yaml_quotes_special_scalars(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = tmp_path / "p"
    root.mkdir()
    discovery = discover_project(root)
    yaml_text = generate_config_yaml(
        discovery,
        project="my project: with # chars",
        database_url="postgresql://user:p@ss word@localhost:5432/db",
    )
    (root / "traceimpact.yml").write_text(yaml_text, encoding="utf-8")
    config = load_config(str(root / "traceimpact.yml"))
    assert config.project == "my project: with # chars"
    assert config.database_url() == "postgresql://user:p@ss word@localhost:5432/db"


def test_write_discovered_queries_exports_runnable_file(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    discovery = discover_project(root)
    target = root / "queries" / "discovered.sql"
    written = write_discovered_queries(discovery.embedded_queries, target, root=root)

    assert written == target
    text = target.read_text(encoding="utf-8")
    assert "Auto-discovered by TraceImpact" in text
    assert "-- name:" in text
    assert "-- description: discovered in app/repository.py" in text
    assert "-- params-json:" in text
    assert "/* traceimpact:qid=" in text
    # The generated file is parseable by TraceImpact and keeps both queries.
    from traceimpact.sql.query_files import load_query_file

    queries = load_query_file(target)
    assert len(queries) == 2
    assert all(q.source_file is not None for q in queries)
    assert all(q.params for q in queries)  # placeholder values were synthesised
    assert all((q.name or "").startswith("discovered_") for q in queries)

    # No extractable SQL returns None and does not create a file.
    empty = tmp_path / "none.sql"
    assert write_discovered_queries([], empty) is None
    assert not empty.exists()


def test_mask_dsn_and_probe_database_failure_are_safe():
    assert mask_dsn("postgresql://user:secret@host:5432/db") == "postgresql://user:***@host:5432/db"
    assert mask_dsn("host=localhost password=secret dbname=db") == "host=localhost password=*** dbname=db"
    assert (
        mask_dsn("host=localhost password='my secret value' dbname=db")
        == "host=localhost password=*** dbname=db"
    )
    assert (
        mask_dsn("postgresql://user@host:5432/db?password=querysecret&sslmode=require")
        == "postgresql://user@host:5432/db?password=***&sslmode=require"
    )
    assert mask_dsn(None) == ""

    probe = probe_database("postgresql://postgres@127.0.0.1:1/does_not_exist", connect_timeout=1)
    assert probe["ok"] is False
    assert "detail" in probe
    assert "does_not_exist" in probe["dsn"]


def test_parse_dotenv_text_variants():
    parsed = parse_dotenv_text(
        "# comment\n"
        "DATABASE_URL=postgresql://u:p@h/db\n"
        "export QUOTED='value with spaces'\n"
        "DOUBLE=\"quoted # hash\"\n"
        "INLINE=value # trailing comment\n"
        "not valid line\n"
        "1BAD=x\n"
    )
    assert parsed == {
        "DATABASE_URL": "postgresql://u:p@h/db",
        "QUOTED": "value with spaces",
        "DOUBLE": "quoted # hash",
        "INLINE": "value",
    }


def test_cli_scan_json_and_write_queries(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    runner = CliRunner()

    scanned = runner.invoke(cli, ["scan", "--dir", str(root), "--json"])
    assert scanned.exit_code == 0, scanned.output
    payload = json.loads(scanned.output)
    assert payload["project_name"] == "shop-service"
    assert payload["query_count"] == 1
    assert payload["schema_change_count"] >= 4
    assert payload["embedded_query_count"] == 2
    assert payload["database_candidates"]
    assert payload["suggested_database_url"].startswith("postgresql://shop:***@")

    exported = runner.invoke(
        cli,
        [
            "scan",
            "--dir",
            str(root),
            "--write-queries",
            "queries/discovered.sql",
            "--json",
        ],
    )
    assert exported.exit_code == 0, exported.output
    exported_payload = json.loads(exported.output)
    assert exported_payload["written_queries"] == "queries/discovered.sql"
    assert (root / "queries" / "discovered.sql").is_file()


def test_cli_scan_db_override_probe(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["scan", "--dir", str(root), "--db", "postgresql://postgres@127.0.0.1:1/nope", "--json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["database_probe"]["ok"] is False
    assert payload["database_candidates"][0]["source"] == "cli"
    assert payload["database_candidates"][0]["url"] == "postgresql://postgres@127.0.0.1:1/nope"


def test_cli_init_uses_discovery_and_extracts_embedded_sql(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    root = _make_project(tmp_path)
    # Remove the standalone query file so init exercises SQL extraction.
    (root / "queries" / "orders.sql").unlink()
    runner = CliRunner()

    result = runner.invoke(cli, ["init", "--dir", str(root), "--extract-queries"])
    assert result.exit_code == 0, result.output
    config_path = root / "traceimpact.yml"
    assert config_path.is_file()
    discovered = root / "queries" / "discovered.sql"
    assert discovered.is_file()

    config = load_config(str(config_path))
    assert config.project == "shop-service"
    assert config.benchmarks.migrations_dir == "migrations"
    assert config.benchmarks.seed_script == "seed.py"
    assert config.database_url() == "postgresql://shop:secret@db.internal:5433/shopdb"
    assert (root / ".traceimpact").is_dir()

    # `--extract-queries` created the query file, so a later `init --force`
    # without `--example` keeps it and rewrites the config from discovery.
    forced = runner.invoke(cli, ["init", "--dir", str(root), "--force", "--no-example"])
    assert forced.exit_code == 0, forced.output
    assert discovered.is_file()
    assert load_config(str(config_path)).project == "shop-service"
