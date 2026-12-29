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
from pydantic import BaseModel, ConfigDict, Field, field_validator

from planguard.errors import ConfigurationError

CONFIG_FILENAMES = ("planguard.yml", "planguard.yaml", ".planguard.yml", ".planguard.yaml")
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def parse_dotenv_text(text: str) -> dict[str, str]:
    """Parse a minimal ``.env`` file (KEY=VALUE, optional ``export``/quotes)."""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        else:
            # Strip an unquoted trailing comment (KEY=value # comment).
            value = re.sub(r"\s+#.*$", "", value).strip()
        values[key] = value
    return values


def load_dotenv(directory: Optional[str | Path] = None, *, override: bool = False) -> dict[str, str]:
    """Load ``.env`` from ``directory`` into ``os.environ`` without overriding.

    This makes ``${DATABASE_URL}`` in ``planguard.yml`` work for local
    development without extra tooling. Real environment variables always win
    unless ``override`` is true.
    """
    base = Path(directory) if directory else Path.cwd()
    dotenv = base / ".env"
    if not dotenv.is_file():
        return {}
    try:
        parsed = parse_dotenv_text(dotenv.read_text(encoding="utf-8"))
    except OSError:
        return {}
    for key, value in parsed.items():
        if override or key not in os.environ:
            os.environ[key] = value
    return parsed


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
    # Named sampling profile: quick | standard | thorough. When a non-standard
    # profile is selected its iteration/warmup values are used unless explicit
    # CLI flags override them.
    profile: str = "standard"
    # Cache policy recorded with every run: warm (keep buffers/session warm
    # after warm-up) or cold (best-effort session reset before warm-up).
    cache_mode: str = "warm"

    @field_validator("profile")
    @classmethod
    def _validate_profile(cls, value: str) -> str:
        from planguard.benchmark.profiles import PROFILES

        key = str(value or "standard").strip().lower()
        if key not in PROFILES:
            raise ValueError(f"unknown benchmark profile '{value}'; use one of: {', '.join(sorted(PROFILES))}")
        return key

    @field_validator("cache_mode")
    @classmethod
    def _validate_cache_mode(cls, value: str) -> str:
        from planguard.benchmark.profiles import normalize_cache_mode

        return normalize_cache_mode(value)


class ThresholdsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latency_pct: float = 20.0
    min_latency_delta_ms: float = 1.0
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


class RuntimeConfig(BaseModel):
    """Runtime capture/analysis defaults (all optional; see docs/configuration)."""

    model_config = ConfigDict(extra="forbid")

    service: str = "app"
    environment: str = "local"
    # Request-level sampling probability (1.0 = capture every request).
    sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    # Bounds for a single capture (events and request scopes).
    max_events: int = Field(default=10_000, ge=1)
    max_requests: int = Field(default=1_000, ge=1)
    # Opt-in application source location capture (off by default for overhead
    # and to avoid storing paths unless explicitly enabled).
    capture_source: bool = False
    # N+1 classification thresholds.
    min_repetitions: int = Field(default=5, ge=2)
    min_distinct_bindings: int = Field(default=2, ge=2)
    # Minimum observed requests on both sides for timing comparisons.
    min_requests_for_comparison: int = Field(default=3, ge=1)


class CiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline: str = "main"
    # When unset, the gate falls back to ``thresholds.gate_fail_on``.
    fail_on: Optional[str] = None
    report: str = "planguard-report.html"
    json_report: str = "planguard-report.json"
    markdown_report: str = "planguard-report.md"
    # PR intelligence provider: auto | github | local | none.
    provider: str = "auto"
    # GitHub check run name shown on the commit/PR.
    check_name: str = "PlanGuard"
    publish_check: bool = True
    publish_comment: bool = True
    # `planguard check` benchmarks only queries affected by changed files when
    # true; set to false to always benchmark the full configured workload.
    changed_queries_only: bool = True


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
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)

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
        load_dotenv(Path.cwd())
        if required:
            raise ConfigurationError(
                "No planguard.yml found.",
                hint="Run 'planguard init' to create one or pass --config.",
            )
        config = Config()
        config.project_root = str(Path.cwd())
        return config

    # Local development convenience: pick up a project .env before expanding
    # ${VAR} references. Existing process environment variables take priority.
    load_dotenv(config_path.resolve().parent)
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
  # Measurement profile: quick | standard | thorough (explicit CLI flags win).
  profile: standard
  # warm keeps buffers/session warm after warm-up; cold performs a best-effort
  # session reset (DISCARD ALL) before warm-up. Neither flushes OS page cache.
  cache_mode: warm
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
  min_latency_delta_ms: 1.0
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
  # PR intelligence: auto | github | local | none
  provider: auto
  check_name: PlanGuard
  publish_check: true
  publish_comment: true
  changed_queries_only: true

runtime:
  # Labels attached to captures created with RuntimeRecorder(recorder_from_config).
  service: app
  environment: local
  # Request-level sampling probability (1.0 = capture all observed requests).
  sample_rate: 1.0
  # Bounded capture limits per capture (events total / request scopes).
  max_events: 10000
  max_requests: 1000
  # Opt-in source location capture (file/line already captured in Python
  # exception traces by the host application). Off by default.
  capture_source: false
  # N+1 classification thresholds (per request).
  min_repetitions: 5
  min_distinct_bindings: 2
  # Minimum observed requests on both sides for runtime compare timing deltas.
  min_requests_for_comparison: 3
"""
