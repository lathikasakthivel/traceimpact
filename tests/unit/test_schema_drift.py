"""Schema catalog comparison helpers and live migration drift detection."""

from __future__ import annotations

from pathlib import Path

import pytest

from traceimpact.config import Config
from traceimpact.errors import BenchmarkError
from traceimpact.impact import drift as drift_module
from traceimpact.impact.catalog import (
    IndexDef,
    SchemaCatalog,
    TableDef,
    build_catalog,
    schema_version,
)
from traceimpact.impact.drift import (
    catalog_version,
    compare_catalogs,
    detect_schema_drift,
    normalize_type,
    replay_catalog,
)

MIGRATION_SQL = """CREATE TABLE orders (
  id serial PRIMARY KEY,
  status text NOT NULL
);
CREATE INDEX idx_orders_status ON orders (status);
"""


def _project(tmp_path: Path, *, mode: str = "scratch", extra: str = "") -> tuple[Config, Path]:
    root = tmp_path / "proj"
    (root / "migrations").mkdir(parents=True)
    (root / "migrations" / "001_initial.sql").write_text(MIGRATION_SQL, encoding="utf-8")
    config_path = root / "traceimpact.yml"
    config_path.write_text(
        "project: drift-test\n"
        "database:\n"
        "  url: postgresql://user:secretpw@localhost:5432/drift_db\n"
        "  adapter: postgres\n"
        "benchmarks:\n"
        "  migrations_dir: migrations\n"
        "isolation:\n"
        f"  mode: {mode}\n"
        + extra,
        encoding="utf-8",
    )
    from traceimpact.config import load_config

    return load_config(str(config_path)), root


def _matching_live() -> SchemaCatalog:
    catalog = SchemaCatalog()
    catalog.tables["orders"] = TableDef(
        "orders",
        {"id": "integer", "status": "text"},
        {"primary_key", "not_null"},
        {"idx_orders_status"},
    )
    catalog.indexes["idx_orders_status"] = IndexDef(
        name="idx_orders_status",
        table="orders",
        columns=["status"],
        unique=False,
        using="btree",
        where=None,
        raw="CREATE INDEX idx_orders_status ON orders USING btree (status)",
    )
    return catalog


class _FakeAdapter:
    instances: list["_FakeAdapter"] = []

    def __init__(self, catalog: SchemaCatalog, *, version: str | None = "16.11"):
        self.catalog = catalog
        self.version = version
        self.dsn = ""
        self.schemas = None
        self.connected = False
        self.closed = False
        self.fail_version = False
        _FakeAdapter.instances.append(self)

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True

    def introspect_catalog(self, *, schemas=None):
        self.schemas = schemas
        return self.catalog

    def server_version(self):
        if self.fail_version:
            raise RuntimeError("version unavailable")
        return self.version


def _factory(catalog: SchemaCatalog, **kwargs):
    def make(dsn, **options):
        adapter = _FakeAdapter(catalog, **kwargs)
        adapter.dsn = dsn
        _FakeAdapter.instances[-1] = adapter
        return adapter

    return make


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("INT", "integer"),
        ("integer", "integer"),
        ("SERIAL", "integer"),
        ("int4", "integer"),
        ("int8", "bigint"),
        ("BIGSERIAL", "bigint"),
        ("timestamptz", "timestamp with time zone"),
        ("TIMESTAMP WITH TIME ZONE", "timestamp with time zone"),
        ("timestamp", "timestamp without time zone"),
        ("DECIMAL(10, 2)", "numeric(10,2)"),
        ("varchar(20)", "character varying(20)"),
        ("bool", "boolean"),
        ("text[]", "text[]"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_type_aliases(raw, expected):
    assert normalize_type(raw) == expected


def test_catalog_version_is_stable_and_content_addressed():
    catalog = _matching_live()
    assert catalog_version(catalog) == catalog_version(catalog)
    assert len(catalog_version(catalog)) == 12

    changed = _matching_live()
    changed.tables["orders"].columns["status"] = "varchar(20)"
    assert catalog_version(changed) != catalog_version(catalog)


def test_compare_catalogs_normalizes_equivalent_types_and_indexes():
    expected = build_catalog([("migrations/001.sql", MIGRATION_SQL)])
    items = compare_catalogs(expected, _matching_live())
    assert items == []


def test_compare_catalogs_reports_typed_high_signal_drift_items():
    expected = build_catalog([("migrations/001.sql", MIGRATION_SQL)])
    live = SchemaCatalog()
    live.tables["orders"] = TableDef(
        "orders",
        {"id": "bigint", "status": "text", "extra": "integer"},
        {"primary_key", "not_null", "orders_email_key"},
        set(),
    )
    live.tables["extra_table"] = TableDef("extra_table", {"id": "integer"}, set(), set())
    live.indexes["idx_extra"] = IndexDef(
        name="idx_extra",
        table="orders",
        columns=["status"],
        unique=True,
        using="btree",
    )

    items = compare_catalogs(expected, live)
    by_key = {
        (i.operation, i.direction, i.table, i.column, i.index, i.constraint): i
        for i in items
    }
    type_item = by_key[("column_type_changed", "different", "orders", "id", None, None)]
    assert type_item.risk == "high"
    assert type_item.expected and type_item.actual
    assert "integer" in type_item.expected.lower()
    assert "bigint" in type_item.actual.lower()

    dropped_index = by_key[("index_dropped", "missing_in_live", "orders", None, "idx_orders_status", None)]
    assert dropped_index.risk == "medium"
    assert "CREATE INDEX" in (dropped_index.expected or "")

    added_column = by_key[("column_added", "extra_in_live", "orders", "extra", None, None)]
    assert added_column.actual == "integer"
    assert added_column.risk == "medium"

    added_table = by_key[("table_added", "extra_in_live", "extra_table", None, None, None)]
    assert added_table.risk == "low"

    added_index = by_key[("index_added", "extra_in_live", "orders", None, "idx_extra", None)]
    assert "CREATE UNIQUE INDEX" in (added_index.actual or "")

    # Named live-only constraints are implementation detail, not drift.
    assert ("constraint_added", "extra_in_live", "orders", None, None, "orders_email_key") not in by_key
    # Items are ordered by risk, highest severity first.
    risks = [i.risk for i in items]
    assert risks == sorted(risks, key=lambda r: {"high": 1, "medium": 2, "low": 3}.get(r, 9))


def test_compare_catalogs_reports_dropped_constraint_kind():
    expected = SchemaCatalog()
    expected.tables["orders"] = TableDef(
        "orders", {"id": "integer"}, {"primary_key", "not_null"}, set()
    )
    live = SchemaCatalog()
    live.tables["orders"] = TableDef("orders", {"id": "integer"}, {"primary_key"}, set())
    items = compare_catalogs(expected, live)
    assert [(i.operation, i.direction, i.table, i.constraint) for i in items] == [
        ("constraint_dropped", "missing_in_live", "orders", "not_null")
    ]
    assert items[0].risk == "medium"


def test_partial_migration_baseline_compares_only_declared_objects():
    expected = SchemaCatalog()
    expected.tables["orders"] = TableDef("orders", {}, set(), {"idx_orders_status"})
    expected.indexes["idx_orders_status"] = IndexDef(
        name="idx_orders_status", table="orders", columns=["status"]
    )
    live = _matching_live()
    # orders is not created by the migration baseline (only an index on it):
    # existing columns/constraints must not be reported as extra drift.
    assert compare_catalogs(expected, live) == []


def test_detect_schema_drift_live_in_sync_masks_password_and_passes_schemas(tmp_path):
    config, root = _project(tmp_path)
    catalog = _matching_live()
    adapters: list[_FakeAdapter] = []

    def make(dsn, **options):
        adapter = _FakeAdapter(catalog)
        adapter.dsn = dsn
        adapters.append(adapter)
        return adapter

    report = detect_schema_drift(
        config,
        schemas=["public", "audit"],
        adapter_factory=make,
    )
    assert report.drifted is False
    assert report.items == []
    assert report.project == "drift-test"
    assert report.expected_tables == ["orders"]
    assert report.live_tables == ["orders"]
    assert report.counts == {"items": 0, "missing_in_live": 0, "extra_in_live": 0, "different": 0, "high": 0}
    assert report.server_version == "16.11"
    assert report.id == f"drift-{report.live_schema_version}"
    assert report.live_schema_version == catalog_version(catalog)
    assert report.migrations_schema_version == schema_version(
        [("migrations/001_initial.sql", MIGRATION_SQL)]
    )
    assert "secretpw" not in (report.live_database or "")
    assert "user:***@localhost" in (report.live_database or "")
    assert report.summary.startswith("No schema drift")
    assert report.metadata["mode"] == "live"
    assert report.metadata["schemas"] == ["public", "audit"]
    assert report.metadata["migration_files"] == ["migrations/001_initial.sql"]
    assert report.metadata["expected_catalog"]["tables"]["orders"]
    assert report.notes and "read-only catalog" in report.notes[0]
    assert len(adapters) == 1
    assert adapters[0].schemas == ["public", "audit"]
    assert adapters[0].connected and adapters[0].closed
    assert adapters[0].dsn.endswith("/drift_db")


def test_detect_schema_drift_live_reports_differences_and_version_failure(tmp_path):
    config, root = _project(tmp_path)
    live = _matching_live()
    live.tables["orders"].columns["status"] = "varchar(20)"
    live.indexes.pop("idx_orders_status")
    live.tables["orders"].indexes.clear()
    live.tables["extra_table"] = TableDef("extra_table", {"id": "integer"}, set(), set())

    adapters: list[_FakeAdapter] = []

    def make(dsn, **options):
        adapter = _FakeAdapter(live)
        adapter.fail_version = True
        adapters.append(adapter)
        return adapter

    report = detect_schema_drift(config, adapter_factory=make)
    assert report.drifted is True
    ops = {i.operation for i in report.items}
    assert {"column_type_changed", "index_dropped", "table_added"} <= ops
    assert report.server_version is None
    assert report.counts["items"] == len(report.items)
    assert report.counts["missing_in_live"] == 1
    assert report.counts["extra_in_live"] == 1
    assert report.counts["different"] == 1
    assert report.counts["high"] == 1
    assert report.summary.startswith("Schema drift detected: 3 difference(s)")
    assert "1 missing in target, 1 extra in target, 1 different" in report.summary
    assert report.live_tables == ["extra_table", "orders"]
    assert adapters[0].closed


def test_detect_schema_drift_requires_database_url_and_migrations(tmp_path, monkeypatch):
    config, root = _project(tmp_path)
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config.database.url = None
    with pytest.raises(BenchmarkError, match="No database URL configured"):
        detect_schema_drift(config, adapter_factory=_factory(_matching_live()))

    missing = tmp_path / "missing.sql"
    with pytest.raises(BenchmarkError, match="Migration file not found"):
        detect_schema_drift(
            config,
            dsn_override="postgresql://x@localhost/db",
            migration_files_explicit=[missing],
            adapter_factory=_factory(_matching_live()),
        )

    empty = tmp_path / "empty"
    (empty / "migrations").mkdir(parents=True)
    config.project_root = str(empty)
    config.benchmarks.migrations_dir = "migrations"
    with pytest.raises(BenchmarkError, match="No migration files found"):
        detect_schema_drift(
            config,
            dsn_override="postgresql://x@localhost/db",
            adapter_factory=_factory(_matching_live()),
        )


def test_detect_schema_drift_accepts_explicit_migrations_and_dsn_override(tmp_path):
    config, root = _project(tmp_path)
    extra_file = root / "later.sql"
    extra_file.write_text(
        "CREATE INDEX idx_orders_status_created ON orders (status, created_at);",
        encoding="utf-8",
    )
    live = _matching_live()
    seen_dsn: list[str] = []

    def make(dsn, **options):
        seen_dsn.append(dsn)
        return _FakeAdapter(live)

    report = detect_schema_drift(
        config,
        dsn_override="postgresql://override:pw@localhost:5433/other_db",
        migration_files_explicit=["migrations/001_initial.sql", "later.sql"],
        adapter_factory=make,
    )
    assert seen_dsn == ["postgresql://override:pw@localhost:5433/other_db"]
    # The later file adds an index the live DB does not have.
    assert report.drifted is True
    assert [i.index for i in report.items] == ["idx_orders_status_created"]
    assert report.metadata["migration_files"] == [
        "migrations/001_initial.sql",
        "later.sql",
    ]
    assert "override:***@" in (report.live_database or "")


def test_detect_schema_drift_replay_uses_isolated_catalog(tmp_path, monkeypatch):
    config, root = _project(tmp_path, mode="scratch")
    replayed = _matching_live()
    calls: list[dict] = []

    def fake_replay(cfg, *, log=None):
        calls.append({"config": cfg, "log": log})
        if log is not None:
            log.append("applied migration 001_initial.sql")
        return replayed, "16.11"

    monkeypatch.setattr(drift_module, "replay_catalog", fake_replay)
    report = detect_schema_drift(config, replay=True)
    assert calls and calls[0]["config"] is config
    assert report.drifted is False
    assert report.metadata["mode"] == "replay"
    assert report.live_database == "isolated:scratch"
    assert any("Replayed 1 migration file(s)" in note for note in report.notes)
    assert "replayed isolated schema" in report.summary
    assert "applied migration 001_initial.sql" in report.notes


def test_replay_requires_isolation_mode(tmp_path, monkeypatch):
    config, root = _project(tmp_path, mode="none")
    monkeypatch.delenv("TRACEIMPACT_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(BenchmarkError, match="requires database isolation"):
        replay_catalog(config)
    with pytest.raises(BenchmarkError, match="requires database isolation"):
        detect_schema_drift(config, replay=True)


def test_replay_catalog_applies_migrations_in_isolation_and_introspects(tmp_path, monkeypatch):
    config, root = _project(tmp_path, mode="scratch")
    events: list[str] = []

    class Provider:
        def session(self):
            import contextlib

            @contextlib.contextmanager
            def ctx():
                events.append("session")
                from traceimpact.benchmark.isolation import IsolationInfo

                yield IsolationInfo(mode="scratch", dsn="postgresql://scratch/db", database="scratch")

            return ctx()

    class Adapter:
        def connect(self):
            events.append("connect")

        def close(self):
            events.append("close")

        def execute(self, sql, params=None):
            events.append(f"execute:{sql}")

        def server_version(self):
            return "16.11"

        def introspect_catalog(self, *, schemas=None):
            events.append("introspect")
            return _matching_live()

    monkeypatch.setattr(drift_module, "create_isolation", lambda cfg, dsn: Provider())
    monkeypatch.setattr(drift_module, "create_adapter", lambda dsn, **opts: Adapter())
    monkeypatch.setattr(
        drift_module,
        "apply_migrations",
        lambda adapter, cfg, log=None: log is not None and log.append("applied migrations"),
    )

    log: list[str] = []
    catalog, version = replay_catalog(config, log=log)
    assert catalog_version(catalog) == catalog_version(_matching_live())
    assert version == "16.11"
    assert log == ["applied migrations"]
    assert events == ["session", "connect", "execute:ANALYZE", "introspect", "close"]
