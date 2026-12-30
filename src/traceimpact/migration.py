"""Idempotent, non-destructive PlanGuard -> TraceImpact file migration.

``traceimpact migrate`` copies legacy PlanGuard configuration and local state
into canonical TraceImpact locations. It never deletes legacy files and never
overwrites an existing TraceImpact file: conflicts are reported and skipped.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from traceimpact.errors import ConfigurationError
from traceimpact.legacy import (
    CANONICAL_CONFIG_FILENAMES,
    CANONICAL_METADATA_DIR,
    CANONICAL_METADATA_PATH,
    LEGACY_CONFIG_FILENAMES,
    LEGACY_METADATA_DIR,
    canonical_config_path_for,
)


@dataclass
class MigrationAction:
    kind: str  # config | state
    status: str  # copied | created | kept | would_copy | would_create
    source: str
    destination: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "status": self.status,
            "source": self.source,
            "destination": self.destination,
            "detail": self.detail,
        }


@dataclass
class MigrationReport:
    root: str
    dry_run: bool = False
    actions: list[MigrationAction] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return any(action.status in {"copied", "created"} for action in self.actions)

    @property
    def would_change(self) -> bool:
        return any(action.status in {"copied", "created", "would_copy", "would_create"} for action in self.actions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "dry_run": self.dry_run,
            "changed": self.changed,
            "would_change": self.would_change,
            "actions": [action.to_dict() for action in self.actions],
        }


def _migrated_config_text(text: str) -> str:
    """Rewrite only known legacy defaults/aliases in a copied config file."""
    replacements = (
        (".planguard/planguard.db", CANONICAL_METADATA_PATH),
        ("planguard-report.", "traceimpact-report."),
        ("${PLANGUARD_", "${TRACEIMPACT_"),
        ("$env:PLANGUARD_", "$env:TRACEIMPACT_"),
        ("$PLANGUARD_", "$TRACEIMPACT_"),
        ("planguard.yml", "traceimpact.yml"),
        ("planguard.yaml", "traceimpact.yaml"),
        ("# PlanGuard configuration", "# TraceImpact configuration"),
        (
            "https://github.com/planguard/planguard",
            "https://github.com/lathikasakthivel/traceimpact",
        ),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def _legacy_config_in_root(root: Path) -> Optional[Path]:
    for name in LEGACY_CONFIG_FILENAMES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def _canonical_config_in_root(root: Path) -> Optional[Path]:
    for name in CANONICAL_CONFIG_FILENAMES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def migrate_legacy(root: str | Path = ".", *, dry_run: bool = False) -> MigrationReport:
    """Copy legacy PlanGuard config/state into TraceImpact locations.

    * Config is copied to the matching canonical filename with known legacy
      defaults (metadata path, report filenames, env var references) updated.
    * Files under ``.planguard/`` (including the SQLite database with
      baselines, runtime captures and verification history) are copied to
      ``.traceimpact/``.
    * Existing canonical files are never overwritten; legacy originals are
      never deleted. Re-running is a no-op once copied.
    """
    base = Path(root).resolve()
    if not base.is_dir():
        raise ConfigurationError(f"Migration directory not found: {base}")
    report = MigrationReport(root=str(base), dry_run=dry_run)

    legacy_config = _legacy_config_in_root(base)
    canonical_config = _canonical_config_in_root(base)
    if legacy_config is not None:
        destination = base / canonical_config_path_for(legacy_config.name)
        if canonical_config is not None:
            report.actions.append(
                MigrationAction(
                    kind="config",
                    status="kept",
                    source=str(legacy_config),
                    destination=str(canonical_config),
                    detail="a TraceImpact config already exists; nothing overwritten and legacy config left untouched",
                )
            )
        elif destination.exists():
            report.actions.append(
                MigrationAction(
                    kind="config",
                    status="kept",
                    source=str(legacy_config),
                    destination=str(destination),
                    detail="destination already exists; nothing overwritten",
                )
            )
        else:
            detail = "copied legacy config with canonical defaults; original left untouched"
            status = "created"
            if dry_run:
                status = "would_create"
            else:
                raw = legacy_config.read_bytes()
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    output = raw
                    detail = "copied legacy config bytes unchanged (not UTF-8); original left untouched"
                else:
                    output = _migrated_config_text(text).encode("utf-8")
                try:
                    destination.write_bytes(output)
                except OSError as exc:
                    raise ConfigurationError(
                        f"Could not create migrated config {destination}: {exc}"
                    ) from exc
            report.actions.append(
                MigrationAction(
                    kind="config",
                    status=status,
                    source=str(legacy_config),
                    destination=str(destination),
                    detail=detail,
                )
            )

    legacy_state = base / LEGACY_METADATA_DIR
    canonical_state = base / CANONICAL_METADATA_DIR
    if legacy_state.is_dir():
        files = sorted(
            path
            for path in legacy_state.rglob("*")
            if path.is_file() and not path.is_symlink()
        )
        if not files:
            report.actions.append(
                MigrationAction(
                    kind="state",
                    status="kept",
                    source=str(legacy_state),
                    destination=str(canonical_state),
                    detail="legacy state directory is empty",
                )
            )
        for source in files:
            relative = source.relative_to(legacy_state)
            # Legacy default DB (plus optional SQLite sidecar files) becomes
            # the canonical database filename; other state files keep names.
            if relative.name == "planguard.db":
                relative = relative.with_name("traceimpact.db")
            elif relative.name.startswith("planguard.db-"):
                relative = relative.with_name("traceimpact.db-" + relative.name[len("planguard.db-") :])
            destination = canonical_state / relative
            if destination.exists():
                report.actions.append(
                    MigrationAction(
                        kind="state",
                        status="kept",
                        source=str(source),
                        destination=str(destination),
                        detail="destination exists; nothing overwritten",
                    )
                )
                continue
            status = "copied"
            if dry_run:
                status = "would_copy"
            else:
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, destination)
                except OSError as exc:
                    raise ConfigurationError(
                        f"Could not copy legacy state file {source} to {destination}: {exc}"
                    ) from exc
            report.actions.append(
                MigrationAction(
                    kind="state",
                    status=status,
                    source=str(source),
                    destination=str(destination),
                    detail=(
                        "would copy legacy state (including SQLite baselines/captures/verifications)"
                        if dry_run
                        else "copied legacy state (including SQLite baselines/captures/verifications); original left untouched"
                    ),
                )
            )

    return report


__all__ = ["MigrationAction", "MigrationReport", "migrate_legacy"]
