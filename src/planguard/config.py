"""Configuration loading and validation for PlanGuard.

Configuration lives in ``planguard.yml`` (or ``planguard.yaml``). Every field
has a sensible default so PlanGuard works with a zero-config invocation that
only supplies a database URL via ``--db`` or ``PLANGUARD_DATABASE_URL``.

Environment variables of the form ``${VAR}`` and ``${VAR:-default}`` are
expanded in string values.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field

from planguard.errors import ConfigurationError

CONFIG_FILENAMES = ("planguard.yml", "planguard.yaml", ".planguard.yml", ".planguard.yaml")
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` / ``${VAR:-default}`` in config values."""
    if isinstance(value, str):

        def _replace(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            return os.environ.get(name, default if default is not None else "")

        return _ENV_PATTERN.sub(_replace, value)
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    return value


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: Optional[str] = None
    adapter: str = "postgres"
    connect_timeout: int = 5
    # Safety cap for EXPLAIN ANALYZE / benchmark statements.
    statement_timeout_ms: int = 120_000


class MetadataConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    store: str = "sqlite"
    path: str = ".planguard/planguard.db"


class BenchmarkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    iterations: int = 20
    warmup: int = 3
    concurrency: int = 1
    timeout_ms: int = 120_000
    queries: list[str] = Field(default_factory=list)
    dataset_sizes: list[int] = Field(default_factory=list)
    seed_script: Optional[str] = None
    seed_sql: Optional[str] = None
    migrations_dir: Optional[str] = None
    migrations_pattern: str = "*.sql"
    # Optional filename filters (fnmatch patterns) applied to migration files.
    migrations_include: list[str] = Field(default_factory=list)
    migrations_exclude: list[str] = Field(default_factory=list)
    # If true (default), each parameter combination from `-- params` is
    # measured independently. Set to false to measure only the first set.
    parameter_sweep: bool = True
    # When benchmarking a non-isolated target database, apply migrations and
    # seed data first. Off by default: PlanGuard never mutates the target
    # database unless explicitly asked to. Isolated runs (scratch/docker) are
    # always prepared from migrations/seed.
    setup_target: bool = False


class ThresholdsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latency_pct: float = 20.0
    buffer_read_pct: float = 50.0
    p_value: float = 0.05
    min_effect: float = 0.3
    scan_change: str = "critical"  # none | info | warning | critical
    join_change: str = "warning"
    max_seq_scan_rows: int = 1000
    row_estimate_error: float = 10.0
    buffer_reads_warning: int = 1000
    nested_loop_loops: int = 1000
    sort_spill_blocks: int = 1
    gate_fail_on: str = "warning"  # none | warning | critical
    min_iterations_for_stats: int = 5


class RegressionWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latency: float = 0.45
    buffers: float = 0.25
    plan: float = 0.20
    estimates: float = 0.10


class RegressionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weights: RegressionWeights = Field(default_factory=RegressionWeights)
    # Multiplier applied to the raw score before clamping to 0..100.
    score_scale: float = 1.0
    critical_score: float = 70.0
    warning_score: float = 35.0


class CodeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    roots: list[str] = Field(default_factory=lambda: ["."])
    languages: list[str] = Field(default_factory=lambda: ["python"])
    exclude: list[str] = Field(
        default_factory=lambda: [".venv", "venv", "node_modules", ".git", "build", "dist", ".planguard"]
    )


class IsolationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str = "scratch"  # scratch | docker | none
    docker_image: str = "postgres:16"
    database: str = "postgres"
    keep: bool = False
    startup_timeout_s: int = 60


class CiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline: str = "main"
    # When unset, the gate falls back to ``thresholds.gate_fail_on``.
    fail_on: Optional[str] = None
    report: str = "planguard-report.html"
    json_report: str = "planguard-report.json"
    markdown_report: str = "planguard-report.md"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str = "planguard"
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    metadata: MetadataConfig = Field(default_factory=MetadataConfig)
    benchmarks: BenchmarkConfig = Field(default_factory=BenchmarkConfig)
    thresholds: ThresholdsConfig = Field(default_factory=ThresholdsConfig)
    regression: RegressionConfig = Field(default_factory=RegressionConfig)
    code: CodeConfig = Field(default_factory=CodeConfig)
    isolation: IsolationConfig = Field(default_factory=IsolationConfig)
    ci: CiConfig = Field(default_factory=CiConfig)

    # Not part of the serialised config; records where it was loaded from.
    source_path: Optional[str] = Field(default=None, exclude=True)
    project_root: Optional[str] = Field(default=None, exclude=True)

    # ------------------------------------------------------------------
    def config_hash(self) -> str:
        payload = self.model_dump(exclude={"source_path", "project_root"})
        # Database URL is environment-specific, not part of benchmark identity.
        if "database" in payload:
            payload["database"].pop("url", None)
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]

    def resolved_path(self, value: str | Path) -> Path:
        """Resolve a path relative to the project root."""
        path = Path(value)
        if path.is_absolute():
            return path
        root = Path(self.project_root) if self.project_root else Path.cwd()
        return root / path

    def database_url(self, override: Optional[str] = None) -> Optional[str]:
        if override:
            return override
        if self.database.url:
            return self.database.url
        return os.environ.get("PLANGUARD_DATABASE_URL") or os.environ.get("DATABASE_URL")


def find_config_file(start: Optional[Path] = None) -> Optional[Path]:
    """Search cwd and parents for a PlanGuard config file."""
    current = (start or Path.cwd()).resolve()
    for directory in [current, *current.parents]:
        for name in CONFIG_FILENAMES:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


def load_config(path: Optional[str | Path] = None, *, required: bool = False) -> Config:
    """Load PlanGuard configuration.

    If ``path`` is omitted, searches for a config file from cwd upwards. If
    none is found, returns defaults (with ``required=True`` raises instead).
    """
    config_path: Optional[Path]
    if path is not None:
        config_path = Path(path)
        if not config_path.is_file():
            raise ConfigurationError(f"Configuration file not found: {config_path}")
    else:
        config_path = find_config_file()

    if config_path is None:
        if required:
            raise ConfigurationError(
                "No planguard.yml found.",
                hint="Run 'planguard init' to create one or pass --config.",
            )
        config = Config()
        config.project_root = str(Path.cwd())
        return config

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"Invalid YAML in {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigurationError(f"Configuration root must be a mapping in {config_path}")

    raw = expand_env(raw)
    try:
        config = Config.model_validate(raw)
    except Exception as exc:  # pydantic ValidationError
        raise ConfigurationError(f"Invalid configuration in {config_path}: {exc}") from exc

    config.source_path = str(config_path.resolve())
    config.project_root = str(config_path.resolve().parent)
    return config


def default_config_yaml() -> str:
    """Template written by ``planguard init``."""
    return """\
# PlanGuard configuration — https://github.com/planguard/planguard
project: my-app

database:
  # PostgreSQL connection string. Prefer an environment variable.
  url: ${PLANGUARD_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}
  adapter: postgres
  statement_timeout_ms: 120000

metadata:
  store: sqlite
  path: .planguard/planguard.db

benchmarks:
  iterations: 20
  warmup: 3
  concurrency: 1
  queries:
    - queries/**/*.sql
  # Optional dataset scaling (requires a seed script or seed SQL).
  dataset_sizes: []
  # seed_script: demo/seed.py
  # migrations_dir: migrations/

thresholds:
  latency_pct: 20
  buffer_read_pct: 50
  p_value: 0.05
  min_effect: 0.3
  scan_change: critical
  join_change: warning
  max_seq_scan_rows: 1000
  row_estimate_error: 10
  # Gate failure level when --fail-on is not passed: none | warning | critical
  gate_fail_on: warning

regression:
  weights:
    latency: 0.45
    buffers: 0.25
    plan: 0.20
    estimates: 0.10

code:
  roots: ["."]
  languages: ["python"]

isolation:
  mode: scratch        # scratch | docker | none
  docker_image: postgres:16
  keep: false

ci:
  baseline: main
  # Optional override for thresholds.gate_fail_on (none | warning | critical).
  # fail_on: warning
  report: planguard-report.html
  json_report: planguard-report.json
  markdown_report: planguard-report.md
"""
