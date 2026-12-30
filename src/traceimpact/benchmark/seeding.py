"""Schema migrations and dataset seeding for isolated benchmark environments."""

from __future__ import annotations

import fnmatch
import os
import subprocess
import sys
from pathlib import Path
from typing import Optional

from traceimpact.adapters.base import DatabaseAdapter
from traceimpact.config import Config
from traceimpact.errors import BenchmarkError


def migration_files(config: Config) -> list[Path]:
    """Return migration files in deterministic order."""
    directory = config.benchmarks.migrations_dir
    if not directory:
        return []
    path = config.resolved_path(directory)
    if not path.is_dir():
        raise BenchmarkError(
            f"Migrations directory not found: {path}",
            hint="Set benchmarks.migrations_dir in traceimpact.yml or create the directory.",
        )
    pattern = config.benchmarks.migrations_pattern or "*.sql"
    files = sorted(p for p in path.glob(pattern) if p.is_file())
    include = config.benchmarks.migrations_include
    exclude = config.benchmarks.migrations_exclude
    if include:
        files = [p for p in files if any(fnmatch.fnmatch(p.name, pat) for pat in include)]
    if exclude:
        files = [p for p in files if not any(fnmatch.fnmatch(p.name, pat) for pat in exclude)]
    return files


def apply_migrations(adapter: DatabaseAdapter, config: Config, *, log: Optional[list[str]] = None) -> list[Path]:
    """Apply every migration file in order using the adapter."""
    files = migration_files(config)
    for file in files:
        sql_text = file.read_text(encoding="utf-8")
        if sql_text.strip():
            adapter.execute_script(sql_text)
            if log is not None:
                log.append(f"applied migration {file.name}")
    return files


def apply_seed(
    adapter: DatabaseAdapter,
    config: Config,
    *,
    dataset_size: Optional[int] = None,
    log: Optional[list[str]] = None,
) -> bool:
    """Run the configured seed script or seed SQL.

    Seed scripts receive ``TRACEIMPACT_DATABASE_URL`` and, when dataset scaling is
    used, ``TRACEIMPACT_DATASET_SIZE`` in their environment. Legacy
    ``PLANGUARD_DATABASE_URL`` / ``PLANGUARD_DATASET_SIZE`` aliases are also set
    for existing seed scripts during the migration period. They are run with
    the current Python interpreter and the project root as working directory.
    """
    size = dataset_size if dataset_size is not None else (config.benchmarks.dataset_sizes[0] if config.benchmarks.dataset_sizes else None)

    if config.benchmarks.seed_script:
        script = config.resolved_path(config.benchmarks.seed_script)
        if not script.is_file():
            raise BenchmarkError(f"Seed script not found: {script}")
        env = os.environ.copy()
        dsn = adapter.dsn if hasattr(adapter, "dsn") else ""
        env["TRACEIMPACT_DATABASE_URL"] = dsn
        env["PLANGUARD_DATABASE_URL"] = dsn  # legacy alias, remove no earlier than 1.0.0
        if size is not None:
            env["TRACEIMPACT_DATASET_SIZE"] = str(size)
            env["PLANGUARD_DATASET_SIZE"] = str(size)  # legacy alias
        env.setdefault("PYTHONPATH", str(Path(config.project_root or ".").resolve()))
        command = [sys.executable, str(script)]
        result = subprocess.run(
            command,
            cwd=config.project_root or None,
            env=env,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if result.returncode != 0:
            raise BenchmarkError(
                f"Seed script failed (exit {result.returncode}): {script}\n"
                f"{result.stderr.strip()[-2000:] or result.stdout.strip()[-2000:]}"
            )
        if log is not None:
            log.append(f"ran seed script {script.name}" + (f" (dataset_size={size})" if size is not None else ""))
        return True

    if config.benchmarks.seed_sql:
        seed_path = config.resolved_path(config.benchmarks.seed_sql)
        if not seed_path.is_file():
            raise BenchmarkError(f"Seed SQL file not found: {seed_path}")
        adapter.execute_script(seed_path.read_text(encoding="utf-8"))
        if log is not None:
            log.append(f"ran seed SQL {seed_path.name}")
        return True

    return False
