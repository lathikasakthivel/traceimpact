"""Zero-configuration project and PostgreSQL discovery.

``traceimpact scan`` and ``traceimpact init`` use this module to inspect a project
without executing application code or mutating anything:

* detect frameworks / ORMs and migration tools from manifests and file layout;
* find SQL query files and migration files;
* extract SQL embedded in Python source code;
* locate seed scripts and likely database URLs (environment, ``.env``,
  Alembic, Django settings, Docker Compose) with secrets masked for display;
* optionally probe PostgreSQL connectivity.

Discovery is deliberately heuristic and read-only. Every suggestion is
reported as a diagnostic so the developer can see and correct it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote, urlsplit

from traceimpact.code_attribution.extractor import extract_queries_from_tree
from traceimpact.code_attribution.mapper import tag_sql
from traceimpact.config import load_dotenv, parse_dotenv_text
from traceimpact.errors import ConfigurationError
from traceimpact.legacy import (
    CANONICAL_CONFIG_FILENAMES,
    LEGACY_CONFIG_FILENAMES,
    env_candidates,
    env_lookup,
)
from traceimpact.models.query import ExtractedQuery
from traceimpact.sql.dependencies import parse_schema_changes
from traceimpact.sql.parser import extract_parameter_names, fingerprint_sql
from traceimpact.sql.query_files import load_query_file

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".traceimpact",
        ".planguard",
        "reports",
        "dist",
        "build",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".idea",
        ".vscode",
        "target",
        "vendor",
        ".next",
        ".nuxt",
        "coverage",
        "htmlcov",
    }
)

_MIGRATION_DIR_CANDIDATES = (
    "migrations",
    "migration",
    "db/migrations",
    "database/migrations",
    "sql/migrations",
    "alembic/versions",
    "prisma/migrations",
    "supabase/migrations",
    "src/db/migrations",
    "app/db/migrations",
    "db/migrate",
    "flyway/sql",
    "liquibase/changelog",
)

_QUERY_DIR_NAMES = frozenset({"queries", "query", "sql", "benchmarks", "performance", "db/queries", "database/queries"})

_SEED_CANDIDATES = (
    "seed.py",
    "seed.sql",
    "seeds/seed.py",
    "seeds/seed.sql",
    "scripts/seed.py",
    "scripts/seed.sql",
    "db/seed.py",
    "db/seed.sql",
    "database/seed.py",
    "database/seed.sql",
    "demo/seed.py",
)

_PLACEHOLDER_MARKERS = ("<", ">", "changeme", "change_me", "example", "your-", "your_", "xxx", "placeholder", "todo")


@dataclass
class DatabaseCandidate:
    source: str
    url: str
    config_value: str
    redacted: str
    env_var: Optional[str] = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "url": self.redacted,
            "config_value": mask_dsn(self.config_value),
            "env_var": self.env_var,
            "note": self.note,
        }


@dataclass
class DiscoveryResult:
    root: Path
    project_name: str = "traceimpact"
    frameworks: list[str] = field(default_factory=list)
    query_files: list[Path] = field(default_factory=list)
    query_count: int = 0
    migration_dir: Optional[Path] = None
    migration_dirs: list[Path] = field(default_factory=list)
    migration_files: list[Path] = field(default_factory=list)
    schema_change_count: int = 0
    seed_script: Optional[Path] = None
    seed_sql: Optional[Path] = None
    code_roots: list[Path] = field(default_factory=list)
    embedded_queries: list[ExtractedQuery] = field(default_factory=list)
    database_candidates: list[DatabaseCandidate] = field(default_factory=list)
    existing_config: Optional[Path] = None
    warnings: list[str] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    database_probe: Optional[dict[str, Any]] = None

    @property
    def suggested_database_url(self) -> Optional[str]:
        return self.database_candidates[0].url if self.database_candidates else None

    @property
    def suggested_config_value(self) -> Optional[str]:
        return self.database_candidates[0].config_value if self.database_candidates else None

    def relative(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root.resolve()).as_posix()
        except (ValueError, OSError):
            return path.as_posix()

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "project_name": self.project_name,
            "frameworks": self.frameworks,
            "query_files": [self.relative(p) for p in self.query_files],
            "query_count": self.query_count,
            "migration_dir": self.relative(self.migration_dir) if self.migration_dir else None,
            "migration_dirs": [self.relative(p) for p in self.migration_dirs],
            "migration_files": [self.relative(p) for p in self.migration_files],
            "schema_change_count": self.schema_change_count,
            "seed_script": self.relative(self.seed_script) if self.seed_script else None,
            "seed_sql": self.relative(self.seed_sql) if self.seed_sql else None,
            "code_roots": [self.relative(p) for p in self.code_roots],
            "embedded_queries": [
                {
                    "id": q.id,
                    "source_file": q.source_file,
                    "source_line": q.source_line,
                    "function": q.function,
                    "class_name": q.class_name,
                    "kind": q.kind,
                    "orm": q.orm,
                    "fingerprint": q.fingerprint,
                    "comment_qid": q.comment_qid,
                    "sql": q.sql,
                }
                for q in self.embedded_queries
            ],
            "embedded_query_count": len(self.embedded_queries),
            "database_candidates": [c.to_dict() for c in self.database_candidates],
            "suggested_database_url": mask_dsn(self.suggested_database_url) if self.suggested_database_url else None,
            "existing_config": str(self.existing_config) if self.existing_config else None,
            "database_probe": self.database_probe,
            "warnings": self.warnings,
            "recommendations": self.recommendations,
        }


def mask_dsn(dsn: Optional[str]) -> str:
    """Hide the password in a PostgreSQL URL/keyword DSN for display."""
    if not dsn:
        return ""
    masked = re.sub(r"(://[^:/@]+):([^@]+)@", r"\1:***@", dsn)
    # Keyword DSNs allow quoted values (including spaces) and URI query strings
    # can carry ``password=...``; cover both instead of stopping at whitespace.
    masked = re.sub(
        r"(password\s*=\s*)(?:'(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\"|[^\s&]+)",
        r"\1***",
        masked,
        flags=re.IGNORECASE,
    )
    return masked


def _read_text(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[:limit]
    except OSError:
        return ""


def _is_ignored(path: Path) -> bool:
    return any(part in IGNORED_DIRS for part in path.parts)


def _walk_files(root: Path, suffix: Optional[str] = None, *, max_depth: int = 8) -> list[Path]:
    results: list[Path] = []
    root = root.resolve()
    for current, dirs, files in os.walk(root):
        current_path = Path(current)
        try:
            depth = len(current_path.relative_to(root).parts)
        except ValueError:
            depth = 0
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".venv")]
        if depth >= max_depth:
            dirs[:] = []
        for name in files:
            if suffix and not name.lower().endswith(suffix):
                continue
            results.append(current_path / name)
    return results


def _detect_project_name(root: Path) -> str:
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        text = _read_text(pyproject)
        try:
            import tomllib  # Python 3.11+

            data = tomllib.loads(text)
            name = (data.get("project") or {}).get("name") or ((data.get("tool") or {}).get("poetry") or {}).get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        except Exception:
            match = re.search(r'(?m)^\s*name\s*=\s*["\']([^"\']+)["\']', text)
            if match:
                return match.group(1).strip()
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(_read_text(package_json))
            if isinstance(data.get("name"), str) and data["name"].strip():
                return data["name"].strip()
        except Exception:
            pass
    return root.name or "traceimpact"


def _manifest_texts(root: Path) -> list[tuple[str, str]]:
    names = {
        "requirements.txt",
        "requirements-dev.txt",
        "requirements.in",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "package.json",
        "Gemfile",
        "go.mod",
        "alembic.ini",
        "Directory.Packages.props",
        "Directory.Build.props",
        "packages.config",
        "global.json",
    }
    texts: list[tuple[str, str]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return texts
    for entry in entries:
        if entry.is_file() and (
            entry.name in names
            or entry.name.startswith("requirements")
            or entry.suffix.lower() == ".csproj"
        ):
            texts.append((entry.name, _read_text(entry)))
    return texts


def _detect_frameworks(root: Path) -> list[str]:
    frameworks: list[str] = []
    manifests = _manifest_texts(root)
    combined = "\n".join(text.lower() for _, text in manifests)
    if (root / "manage.py").is_file() or "django" in combined:
        frameworks.append("django")
    if "flask" in combined:
        frameworks.append("flask")
    if "fastapi" in combined:
        frameworks.append("fastapi")
    if "sqlalchemy" in combined or "alembic" in combined or (root / "alembic.ini").is_file():
        frameworks.append("sqlalchemy")
    if (root / "alembic.ini").is_file() or "alembic" in combined or (root / "alembic" / "env.py").is_file():
        if "alembic" not in frameworks:
            frameworks.append("alembic")
    # Node ecosystem signals.
    package_json = root / "package.json"
    node_deps: set[str] = set()
    if package_json.is_file():
        try:
            data = json.loads(_read_text(package_json))
            for section in ("dependencies", "devDependencies"):
                deps = data.get(section) or {}
                if isinstance(deps, dict):
                    node_deps.update(deps.keys())
        except Exception:
            pass
    if "@prisma/client" in node_deps or "prisma" in node_deps or (root / "prisma").is_dir():
        frameworks.append("prisma")
    if "typeorm" in node_deps:
        frameworks.append("typeorm")
    if "sequelize" in node_deps:
        frameworks.append("sequelize")
    if "knex" in node_deps:
        frameworks.append("knex")
    if "drizzle-orm" in node_deps:
        frameworks.append("drizzle")
    if "pg" in node_deps and not any(f in frameworks for f in ("prisma", "typeorm", "sequelize", "knex", "drizzle")):
        frameworks.append("node-pg")
    if "rails" in combined or (root / "Gemfile").is_file() and "activerecord" in combined:
        frameworks.append("rails")
    if (root / "go.mod").is_file() and ("pgx" in combined or "gorm" in combined):
        frameworks.append("go-sql")
    # .NET / Entity Framework Core signals.
    cs_manifests = "\n".join(
        text.lower()
        for name, text in manifests
        if name.endswith((".csproj", ".props", ".config"))
    )
    ef_manifest = "entityframeworkcore" in cs_manifests
    ef_code = False
    has_cs = False
    if not ef_manifest:
        try:
            for path in root.rglob("*.cs"):
                try:
                    rel_parts = path.relative_to(root).parts
                except ValueError:
                    continue
                if any(part in IGNORED_DIRS for part in rel_parts):
                    continue
                has_cs = True
                text = _read_text(path)
                if (
                    "Microsoft.EntityFrameworkCore" in text
                    or "DbContext" in text
                    or "DbSet<" in text
                    or "FromSqlRaw" in text
                    or "FromSqlInterpolated" in text
                ):
                    ef_code = True
                    break
        except OSError:
            pass
    if ef_manifest or ef_code:
        frameworks.append("dotnet")
        frameworks.append("efcore")
    elif cs_manifests or has_cs or (root / "Program.cs").is_file():
        frameworks.append("dotnet")
    return list(dict.fromkeys(frameworks))


def _find_migration_dirs(root: Path) -> list[Path]:
    found: list[Path] = []
    for relative in _MIGRATION_DIR_CANDIDATES:
        candidate = root / relative
        if candidate.is_dir():
            found.append(candidate)
    # Also look for directories literally named migrations/migration up to depth 4.
    root_resolved = root.resolve()
    for current, dirs, _files in os.walk(root_resolved):
        current_path = Path(current)
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        try:
            depth = len(current_path.relative_to(root_resolved).parts)
        except ValueError:
            depth = 0
        if depth >= 4:
            dirs[:] = []
            continue
        for name in list(dirs):
            if name in {"migrations", "migration"}:
                candidate = current_path / name
                if candidate not in found:
                    found.append(candidate)
    # Keep only directories that contain SQL migration files.
    with_sql: list[Path] = []
    for directory in found:
        if _is_ignored(directory.relative_to(root)) if directory.is_relative_to(root) else False:
            continue
        sql_files = sorted(p for p in directory.rglob("*.sql") if p.is_file() and not _is_ignored(p.relative_to(root)))
        if sql_files:
            with_sql.append(directory)
    return with_sql


def _migration_files_for(directory: Path, root: Path) -> list[Path]:
    files = [p for p in directory.rglob("*.sql") if p.is_file() and not _is_ignored(p.relative_to(root))]
    return sorted(files, key=lambda p: p.relative_to(root).as_posix().lower())


def _score_query_file(path: Path, root: Path) -> int:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        relative = path
    parts = [part.lower() for part in relative.parts[:-1]]
    score = 0
    if any(part in _QUERY_DIR_NAMES or part in {"queries", "query", "sql", "benchmarks", "performance"} for part in parts):
        score += 3
    name = path.name.lower()
    if name in {"schema.sql", "dump.sql", "init.sql", "structure.sql"} or "dump" in name:
        score -= 3
    if any(part in {"seed", "seeds", "fixtures", "data", "migrations", "migration"} for part in parts):
        score -= 4
    text = _read_text(path, limit=50_000)
    if re.search(r"(?m)^\s*--\s*(?:name|params|params-json|param-set|param|tag)\s*:", text, re.IGNORECASE):
        score += 2
    if re.search(r"\b(SELECT|WITH)\b", text, re.IGNORECASE):
        score += 1
    if re.match(r"^\s*(?:--[^\n]*\n\s*)*(CREATE|ALTER|DROP)\b", text, re.IGNORECASE) and not re.search(
        r"\bSELECT\b", text, re.IGNORECASE
    ):
        score -= 3
    return score


def _find_query_files(root: Path, migration_dirs: list[Path]) -> list[Path]:
    migration_resolved = {p.resolve() for p in migration_dirs}
    scored: list[tuple[int, str, Path]] = []
    for path in _walk_files(root, suffix=".sql"):
        resolved = path.resolve()
        if any(resolved == m or m in resolved.parents for m in migration_resolved):
            continue
        score = _score_query_file(path, root)
        if score > 0:
            scored.append((score, path.relative_to(root).as_posix(), path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:200]]


def _find_seed(root: Path) -> tuple[Optional[Path], Optional[Path]]:
    script: Optional[Path] = None
    sql: Optional[Path] = None
    for relative in _SEED_CANDIDATES:
        candidate = root / relative
        if not candidate.is_file():
            continue
        if candidate.suffix == ".py" and script is None:
            script = candidate
        elif candidate.suffix == ".sql" and sql is None:
            sql = candidate
    return script, sql


def validate_database_url(value: str, *, source: str = "Database URL") -> str:
    """Validate and normalize a user-supplied PostgreSQL URL with helpful errors.

    Passwords are never echoed back in error messages. SQLAlchemy-style
    ``postgresql+psycopg://`` and short ``postgres://`` spellings are accepted
    and normalized to ``postgresql://``.
    """
    raw_text = str(value or "").strip()
    if not raw_text:
        raise ConfigurationError(
            f"{source} is empty.",
            hint="Use postgresql://user:password@host:5432/database (or omit it and set TRACEIMPACT_DATABASE_URL).",
        )
    raw = _normalize_sqlalchemy_url(raw_text)
    if not (raw.lower().startswith("postgresql://") or raw.lower().startswith("postgres://")):
        raise ConfigurationError(
            f"{source} must be a PostgreSQL URL, got: {mask_dsn(raw_text) or raw_text[:60]}",
            hint="TraceImpact supports PostgreSQL only. Use postgresql://user:password@host:5432/database.",
        )
    try:
        parsed = urlsplit(raw)
        _ = parsed.port  # validates the port number
    except ValueError as exc:
        raise ConfigurationError(
            f"{source} has an invalid port or host: {mask_dsn(raw)}",
            hint="Use postgresql://user:password@host:5432/database with a numeric port between 1 and 65535.",
        ) from exc
    if parsed.hostname is None and "host=" not in parsed.query:
        raise ConfigurationError(
            f"{source} is missing a host: {mask_dsn(raw)}",
            hint="Use postgresql://user:password@localhost:5432/database (or add ?host=/var/run/postgresql for a Unix socket).",
        )
    database = parsed.path.lstrip("/")
    if not database:
        raise ConfigurationError(
            f"{source} is missing a database name: {mask_dsn(raw)}",
            hint="Add the database name, for example postgresql://user:password@localhost:5432/myapp.",
        )
    return raw


def connection_failure_hint(message: str) -> str:
    """Turn common PostgreSQL connection errors into actionable next steps."""
    text = (message or "").lower()
    if "password authentication failed" in text or "authentication failed" in text:
        return "Check the username/password (or ~/.pgpass / PGPASSWORD) and that the role can connect to this database."
    if "no password supplied" in text:
        return "The server requires a password. Add one to the URL or use ~/.pgpass / PGPASSWORD; avoid committing secrets to traceimpact.yml."
    if "connection refused" in text or "could not connect" in text or "server closed the connection" in text:
        return "Is PostgreSQL running and listening on that host/port? For local servers try localhost:5432 or the port shown in postgresql.conf."
    if "timeout" in text or "timed out" in text:
        return "The host did not respond in time. Check the hostname/firewall, VPN, and database.connect_timeout in traceimpact.yml."
    if "does not exist" in text and "database" in text:
        return "The database name was not found. Create it or point database.url / --db at an existing database."
    if "does not exist" in text and "role" in text:
        return "The PostgreSQL role was not found. Check the username in the connection URL."
    if "name or service not known" in text or "getaddrinfo" in text or "could not translate host" in text:
        return "The host name could not be resolved. Check the host in database.url / --db and your DNS/connection string."
    if "ssl" in text:
        return "TLS negotiation failed. Check sslmode in the URL (for local development try ?sslmode=disable if the server has no TLS)."
    if "too many connections" in text or "too many clients" in text:
        return "The server has reached max_connections. Close other clients or raise max_connections."
    return "Run 'traceimpact doctor --db <url>' after fixing the URL, and verify the server is reachable."


def _usable_postgres_url(value: Optional[str]) -> bool:
    if not value:
        return False
    lowered = value.lower()
    if not (lowered.startswith("postgresql://") or lowered.startswith("postgres://")):
        return False
    return not any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def _candidate_from_url(source: str, url: str, *, env_var: Optional[str] = None, config_value: Optional[str] = None, note: str = "") -> DatabaseCandidate:
    if env_var:
        config_value = config_value or f"${{{env_var}}}"
    return DatabaseCandidate(
        source=source,
        url=url,
        config_value=config_value or url,
        redacted=mask_dsn(url),
        env_var=env_var,
        note=note,
    )


def _normalize_sqlalchemy_url(url: str) -> str:
    url = url.strip().strip('"').strip("'")
    url = re.sub(r"^postgresql\+\w+://", "postgresql://", url)
    url = re.sub(r"^postgres://", "postgresql://", url)
    return url


def _resolve_shell_default(value: str) -> str:
    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        resolved = env_lookup(name)
        if resolved is not None:
            return resolved
        return default if default is not None else ""

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}", repl, value)


def _parse_alembic_url(root: Path) -> Optional[str]:
    ini = root / "alembic.ini"
    if not ini.is_file():
        return None
    text = _read_text(ini)
    match = re.search(r"(?m)^\s*sqlalchemy\.url\s*=\s*(.+?)\s*$", text)
    if not match:
        return None
    url = _normalize_sqlalchemy_url(_resolve_shell_default(match.group(1)))
    return url if _usable_postgres_url(url) else None


def _parse_django_url(root: Path) -> Optional[str]:
    settings_files: list[Path] = []
    for path in _walk_files(root, suffix=".py", max_depth=5):
        name = path.name.lower()
        if name == "settings.py" or name.startswith("settings_") or path.parent.name == "settings":
            if "site-packages" not in str(path) and "migrations" not in path.parts:
                settings_files.append(path)
        if len(settings_files) >= 30:
            break
    for path in settings_files:
        text = _read_text(path)
        if "DATABASES" not in text or "postgresql" not in text.lower():
            continue
        engine = re.search(r"['\"]ENGINE['\"]\s*:\s*['\"]([^'\"]+)['\"]", text)
        if not engine or "postgres" not in engine.group(1).lower():
            continue
        fields: dict[str, str] = {}
        for key in ("NAME", "USER", "PASSWORD", "HOST", "PORT"):
            match = re.search(
                rf"['\"]{key}['\"]\s*:\s*(?:os\.environ\.get\(\s*)?['\"]([^'\"]*)['\"]", text
            )
            if match:
                fields[key] = match.group(1)
        name = fields.get("NAME")
        if not name or any(marker in name.lower() for marker in ("<", "changeme", "example")):
            continue
        user = fields.get("USER", "")
        password = fields.get("PASSWORD", "")
        host = fields.get("HOST") or "localhost"
        port = fields.get("PORT") or "5432"
        auth = ""
        if user:
            auth = quote(user, safe="")
            if password:
                auth += ":" + quote(password, safe="")
            auth += "@"
        url = f"postgresql://{auth}{host}:{port}/{name}"
        if _usable_postgres_url(url):
            return url
    return None


def _parse_docker_compose(root: Path) -> Optional[str]:
    for filename in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
        path = root / filename
        if not path.is_file():
            continue
        text = _read_text(path)
        if not re.search(r"image:\s*['\"]?postgres", text, re.IGNORECASE):
            continue
        env: dict[str, str] = {}
        for key in ("POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_HOST_AUTH_METHOD"):
            match = re.search(rf"{key}\s*[:=]\s*['\"]?([^\s'\"]+)", text)
            if match:
                env[key] = _resolve_shell_default(match.group(1))
        port_match = re.search(r"['\"]?(\d{2,5}):5432['\"]?", text)
        port = port_match.group(1) if port_match else "5432"
        database = env.get("POSTGRES_DB", "postgres")
        user = env.get("POSTGRES_USER", "postgres")
        password = env.get("POSTGRES_PASSWORD", "")
        auth = quote(user, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        auth += "@"
        url = f"postgresql://{auth}localhost:{port}/{database}"
        if _usable_postgres_url(url):
            return url
    return None


def _database_candidates(root: Path, *, ignore_config_url: bool = False) -> list[DatabaseCandidate]:
    candidates: list[DatabaseCandidate] = []
    seen_urls: set[str] = set()

    def add(candidate: Optional[DatabaseCandidate]) -> None:
        if candidate is None or candidate.url in seen_urls:
            return
        seen_urls.add(candidate.url)
        candidates.append(candidate)

    for env_var, value in env_candidates(
        ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL")
    ):
        if _usable_postgres_url(value):
            add(_candidate_from_url(f"environment:{env_var}", value, env_var=env_var))

    if not ignore_config_url:
        for config_name in (*CANONICAL_CONFIG_FILENAMES, *LEGACY_CONFIG_FILENAMES):
            config_path = root / config_name
            if not config_path.is_file():
                continue
            config_text = _read_text(config_path)
            match = re.search(r"(?m)^\s*url:\s*['\"]?([^'\"\s#]+)['\"]?", config_text)
            if not match:
                continue
            raw_value = match.group(1)
            resolved = _normalize_sqlalchemy_url(_resolve_shell_default(raw_value))
            if _usable_postgres_url(resolved):
                legacy = config_name in LEGACY_CONFIG_FILENAMES
                add(
                    _candidate_from_url(
                        f"config:{config_name}",
                        resolved,
                        config_value=raw_value,
                        note=(
                            "database.url from legacy PlanGuard configuration (run 'traceimpact migrate')"
                            if legacy
                            else "database.url from existing TraceImpact configuration"
                        ),
                    )
                )

    dotenv = root / ".env"
    if dotenv.is_file():
        values = parse_dotenv_text(_read_text(dotenv))
        for key, value in env_candidates(
            ("TRACEIMPACT_DATABASE_URL", "DATABASE_URL", "POSTGRES_URL"), values
        ):
            if _usable_postgres_url(value):
                add(_candidate_from_url(f"dotenv:.env:{key}", value, env_var=key, note="loaded automatically from .env"))

    alembic = _parse_alembic_url(root)
    if alembic:
        add(_candidate_from_url("alembic.ini", alembic, note="sqlalchemy.url from alembic.ini"))

    django = _parse_django_url(root)
    if django:
        add(_candidate_from_url("django-settings", django, note="DATABASES entry in Django settings"))

    compose = _parse_docker_compose(root)
    if compose:
        add(_candidate_from_url("docker-compose", compose, note="PostgreSQL service in Docker Compose"))
    return candidates


def _extract_embedded(root: Path, migration_dirs: list[Path]) -> list[ExtractedQuery]:
    exclude = set(IGNORED_DIRS) | {"tests", "test", "migrations", "migration", "alembic"}
    try:
        extracted = extract_queries_from_tree(
            [root], languages=["python", "csharp"], exclude=sorted(exclude)
        )
    except Exception:
        return []
    filtered: list[ExtractedQuery] = []
    seen: set[str] = set()
    for item in extracted:
        if not item.sql:
            continue
        # Skip anything inside a migration directory.
        try:
            file_path = Path(item.source_file).resolve()
            if any(m.resolve() in file_path.parents for m in migration_dirs):
                continue
        except OSError:
            pass
        key = item.fingerprint or fingerprint_sql(item.sql)
        if key in seen:
            continue
        seen.add(key)
        filtered.append(item)
        if len(filtered) >= 300:
            break
    return filtered


def probe_database(dsn: str, *, adapter: str = "postgres", connect_timeout: int = 3) -> dict[str, Any]:
    """Attempt a read-only connection to verify a discovered database URL."""
    from traceimpact.adapters import create_adapter
    from traceimpact.errors import TraceImpactError

    result: dict[str, Any] = {"ok": False, "detail": "", "server_version": None, "dsn": mask_dsn(dsn)}
    try:
        db = create_adapter(dsn, adapter=adapter, connect_timeout=connect_timeout)
        db.connect()
        try:
            result["ok"] = True
            result["server_version"] = db.server_version()
            result["detail"] = f"connected (server {result['server_version']})"
        finally:
            db.close()
    except TraceImpactError as exc:
        result["detail"] = exc.message
    except Exception as exc:  # pragma: no cover - defensive
        result["detail"] = str(exc)
    return result


def discover_project(
    root: str | Path = ".",
    *,
    check_db: bool = False,
    database_url: Optional[str] = None,
    ignore_config_url: bool = False,
) -> DiscoveryResult:
    """Inspect a project directory and return a :class:`DiscoveryResult`."""
    root_path = Path(root).resolve()
    result = DiscoveryResult(root=root_path, project_name=_detect_project_name(root_path))
    result.frameworks = _detect_frameworks(root_path)
    result.existing_config = next(
        (
            root_path / name
            for name in (*CANONICAL_CONFIG_FILENAMES, *LEGACY_CONFIG_FILENAMES)
            if (root_path / name).is_file()
        ),
        None,
    )
    if result.existing_config is not None and result.existing_config.name in LEGACY_CONFIG_FILENAMES:
        result.warnings.append(
            f"Legacy PlanGuard configuration found ({result.existing_config.name}); "
            "run 'traceimpact migrate' to copy it to TraceImpact names."
        )

    migration_dirs = _find_migration_dirs(root_path)
    result.migration_dirs = migration_dirs
    if migration_dirs:
        # Prefer the directory with the most SQL files, then the shallowest path.
        migration_dirs_sorted = sorted(
            migration_dirs,
            key=lambda d: (-len(_migration_files_for(d, root_path)), len(d.relative_to(root_path).parts), d.as_posix()),
        )
        result.migration_dir = migration_dirs_sorted[0]
        result.migration_files = _migration_files_for(result.migration_dir, root_path)
        changes = 0
        for file in result.migration_files:
            changes += len(parse_schema_changes(_read_text(file)))
        result.schema_change_count = changes
        if len(migration_dirs) > 1:
            others = ", ".join(d.relative_to(root_path).as_posix() for d in migration_dirs if d != result.migration_dir)
            result.warnings.append(f"Multiple migration directories found; using '{result.relative(result.migration_dir)}' (also: {others}).")

    result.query_files = _find_query_files(root_path, migration_dirs)
    for file in result.query_files:
        try:
            result.query_count += len(load_query_file(file))
        except Exception as exc:
            result.warnings.append(f"Could not parse query file {result.relative(file)}: {exc}")

    result.seed_script, result.seed_sql = _find_seed(root_path)

    if (root_path / "src").is_dir():
        result.code_roots = [root_path / "src"]
    elif (root_path / "app").is_dir():
        result.code_roots = [root_path / "app"]
    elif (root_path / "apps").is_dir():
        result.code_roots = [root_path / "apps"]
    else:
        result.code_roots = [root_path]

    result.embedded_queries = _extract_embedded(root_path, migration_dirs)
    result.database_candidates = _database_candidates(root_path, ignore_config_url=ignore_config_url)

    if not result.frameworks and (result.query_files or result.embedded_queries):
        result.frameworks = ["raw-sql"]

    if database_url:
        candidate = _candidate_from_url("cli", database_url)
        result.database_candidates.insert(0, candidate)
        result.database_probe = probe_database(database_url)
    elif check_db and result.database_candidates:
        result.database_probe = probe_database(result.database_candidates[0].url)

    # Diagnostics and recommendations.
    if result.existing_config is None:
        result.recommendations.append("Run 'traceimpact init' to generate a tailored traceimpact.yml.")
    if not result.query_files:
        if result.embedded_queries:
            result.recommendations.append(
                f"No standalone query files found, but {len(result.embedded_queries)} SQL query(ies) were found in application code. "
                "Run 'traceimpact init --extract-queries' or 'traceimpact scan --write-queries queries/discovered.sql' to export them."
            )
        else:
            result.recommendations.append(
                "No query files found. Add .sql files under queries/ (with '-- name:' and '-- params:' directives) or pass --queries."
            )
    if result.migration_dir is None:
        result.recommendations.append("No SQL migration directory found. Set benchmarks.migrations_dir if your project has one.")
    if not result.database_candidates:
        result.recommendations.append(
            "No PostgreSQL URL found. Set TRACEIMPACT_DATABASE_URL or pass --db postgresql://user:pass@host:5432/db."
        )
    elif result.database_probe is not None and not result.database_probe.get("ok"):
        result.recommendations.append(
            f"Database probe failed for {result.database_probe.get('dsn')}: {result.database_probe.get('detail')}"
        )
    if result.query_files and result.query_count == 0:
        result.warnings.append("Query files were found but contained no parseable SQL statements.")
    if result.embedded_queries and len(result.embedded_queries) >= 300:
        result.warnings.append("Embedded query extraction stopped at 300 unique queries.")
    return result


def _yaml_scalar(value: str) -> str:
    if re.match(r"^[A-Za-z0-9_./:@+\-]+$", value) and not value.startswith(("-", "?", ":")):
        return value
    return json.dumps(value)


def _query_patterns_for(result: DiscoveryResult) -> list[str]:
    if not result.query_files:
        return ["queries/**/*.sql"]
    relatives = [result.relative(p) for p in result.query_files]
    top_dirs = {Path(rel).parts[0] for rel in relatives if len(Path(rel).parts) > 1}
    if len(top_dirs) == 1 and len(relatives) > 1:
        return [f"{next(iter(top_dirs))}/**/*.sql"]
    if len(relatives) <= 12:
        return relatives
    # Too many scattered files: group by parent directory.
    parents = sorted({Path(rel).parent.as_posix() for rel in relatives})
    return [f"{parent}/**/*.sql" if parent != "." else "*.sql" for parent in parents]


def generate_config_yaml(
    result: DiscoveryResult,
    *,
    project: Optional[str] = None,
    database_url: Optional[str] = None,
    query_patterns: Optional[list[str]] = None,
) -> str:
    """Generate a tailored, commented ``traceimpact.yml`` from discovery."""
    project_name = project or result.project_name or "traceimpact"
    if database_url:
        url_line = database_url
    elif result.suggested_config_value:
        url_line = result.suggested_config_value
    else:
        url_line = "${TRACEIMPACT_DATABASE_URL:-postgresql://postgres:postgres@localhost:5432/postgres}"

    patterns = query_patterns or _query_patterns_for(result)
    languages = ["python"]
    if any(f in {"efcore", "dotnet"} for f in result.frameworks):
        languages.append("csharp")
    lines: list[str] = [
        "# TraceImpact configuration — generated by 'traceimpact init' from project discovery.",
        f"project: {_yaml_scalar(project_name)}",
        "",
        "database:",
        "  # PostgreSQL connection string. Prefer an environment variable.",
        f"  url: {_yaml_scalar(url_line)}",
        "  adapter: postgres",
        "  statement_timeout_ms: 120000",
        "",
        "metadata:",
        "  store: sqlite",
        "  path: .traceimpact/traceimpact.db",
        "",
        "benchmarks:",
        "  profile: standard  # quick | standard | thorough",
        "  cache_mode: warm   # warm | cold (session reset only)",
        "  iterations: 20",
        "  warmup: 3",
        "  concurrency: 1",
        "  queries:",
    ]
    for pattern in patterns:
        lines.append(f"    - {_yaml_scalar(pattern)}")
    lines.append("  # Optional dataset scaling (requires a seed script or seed SQL).")
    lines.append("  dataset_sizes: []")
    if result.seed_script is not None:
        lines.append(f"  seed_script: {_yaml_scalar(result.relative(result.seed_script))}")
    else:
        lines.append("  # seed_script: seed.py")
    if result.seed_sql is not None:
        lines.append(f"  seed_sql: {_yaml_scalar(result.relative(result.seed_sql))}")
    if result.migration_dir is not None:
        lines.append(f"  migrations_dir: {_yaml_scalar(result.relative(result.migration_dir))}")
    else:
        lines.append("  # migrations_dir: migrations/")
    lines.extend(
        [
            "",
            "thresholds:",
            "  latency_pct: 20",
            "  min_latency_delta_ms: 1.0",
            "  buffer_read_pct: 50",
            "  p_value: 0.05",
            "  min_effect: 0.3",
            "  scan_change: critical",
            "  join_change: warning",
            "  max_seq_scan_rows: 1000",
            "  row_estimate_error: 10",
            "  # Gate failure level when --fail-on is not passed: none | warning | critical",
            "  gate_fail_on: warning",
            "",
            "regression:",
            "  weights:",
            "    latency: 0.45",
            "    buffers: 0.25",
            "    plan: 0.20",
            "    estimates: 0.10",
            "",
            "code:",
            "  roots: [\".\"]",
            f"  languages: {json.dumps(languages)}",
            "",
            "isolation:",
            "  mode: scratch        # scratch | docker | none",
            "  docker_image: postgres:16",
            "  keep: false",
            "",
            "ci:",
            "  baseline: main",
            "  # Optional override for thresholds.gate_fail_on (none | warning | critical).",
            "  # fail_on: warning",
            "  report: traceimpact-report.html",
            "  json_report: traceimpact-report.json",
            "  markdown_report: traceimpact-report.md",
            "  provider: auto",
            "  check_name: TraceImpact",
            "  publish_check: true",
            "  publish_comment: true",
            "  changed_queries_only: true",
            "",
        ]
    )
    return "\n".join(lines)


def _sanitize_identifier(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", value).strip("_").lower()
    if not cleaned:
        cleaned = "query"
    if cleaned[0].isdigit():
        cleaned = f"q_{cleaned}"
    return cleaned[:60]


def write_discovered_queries(
    queries: Iterable[ExtractedQuery],
    path: str | Path,
    *,
    root: Optional[str | Path] = None,
    limit: int = 200,
) -> Optional[Path]:
    """Export SQL discovered in application code into a runnable query file.

    Each query gets a ``-- name:`` directive, a ``traceimpact:qid`` tag (legacy
    ``planguard:qid`` tags are recognised but not duplicated), and
    placeholder parameter values (``1``) for any named placeholders so the
    first scan/benchmark can run without hand-editing. The generated file is
    clearly marked as auto-discovered and should be reviewed by a developer.
    """
    target = Path(path)
    base = Path(root).resolve() if root else None
    blocks: list[str] = []
    used_ids: set[str] = set()
    seen_fingerprints: set[str] = set()
    for item in queries:
        if not item.sql or item.kind not in {"raw_sql", "query_comment"}:
            continue
        fp = item.fingerprint or fingerprint_sql(item.sql)
        if fp in seen_fingerprints:
            continue
        seen_fingerprints.add(fp)
        source = Path(item.source_file)
        if base is not None:
            try:
                source_display = source.resolve().relative_to(base).as_posix()
            except (ValueError, OSError):
                source_display = source.as_posix()
        else:
            source_display = source.as_posix()
        raw_name = item.comment_qid or f"discovered_{item.function or item.class_name or source.stem}_{item.source_line}"
        qid = _sanitize_identifier(raw_name)
        suffix = 2
        base_qid = qid
        while qid in used_ids:
            qid = f"{base_qid}_{suffix}"
            suffix += 1
        used_ids.add(qid)
        sql = item.sql.strip()
        if not re.search(r"/\*\s*(?:traceimpact|planguard):qid=", sql, re.IGNORECASE):
            sql = tag_sql(sql, qid)
        if not sql.rstrip().endswith(";"):
            sql = sql.rstrip() + ";"
        description = f"discovered in {source_display}:{item.source_line}"
        if item.class_name and item.function:
            description += f" ({item.class_name}.{item.function})"
        elif item.function:
            description += f" ({item.function})"
        directives = [f"-- name: {qid}", f"-- description: {description}"]
        param_names = extract_parameter_names(sql)
        if param_names:
            params = {name: 1 for name in param_names}
            directives.append("-- params-json: " + json.dumps([params]))
        blocks.append("\n".join(directives) + "\n" + sql)
        if len(blocks) >= limit:
            break
    if not blocks:
        return None
    header = (
        "-- Auto-discovered by TraceImpact from SQL embedded in application code.\n"
        "-- Review query names and placeholder parameter values before committing.\n\n"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(header + "\n\n".join(blocks) + "\n", encoding="utf-8")
    return target


__all__ = [
    "DatabaseCandidate",
    "DiscoveryResult",
    "IGNORED_DIRS",
    "discover_project",
    "generate_config_yaml",
    "load_dotenv",
    "mask_dsn",
    "probe_database",
    "write_discovered_queries",
]
