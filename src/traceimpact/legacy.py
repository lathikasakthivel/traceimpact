"""Compatibility helpers for projects migrating from PlanGuard to TraceImpact.

PlanGuard was renamed to TraceImpact in 0.5.0. This module centralises the
legacy names and read-only fallbacks so the rest of the codebase has one
canonical TraceImpact implementation. Legacy values are only consulted when
the canonical TraceImpact value is absent; nothing here deletes or overwrites
existing files.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional

CANONICAL_ENV_PREFIX = "TRACEIMPACT_"
LEGACY_ENV_PREFIX = "PLANGUARD_"

CANONICAL_CONFIG_FILENAMES = (
    "traceimpact.yml",
    "traceimpact.yaml",
    ".traceimpact.yml",
    ".traceimpact.yaml",
)
LEGACY_CONFIG_FILENAMES = (
    "planguard.yml",
    "planguard.yaml",
    ".planguard.yml",
    ".planguard.yaml",
)

CANONICAL_METADATA_DIR = ".traceimpact"
CANONICAL_METADATA_PATH = ".traceimpact/traceimpact.db"
LEGACY_METADATA_DIR = ".planguard"
LEGACY_METADATA_PATH = ".planguard/planguard.db"

CANONICAL_SUMMARY_MARKER = "<!-- traceimpact:summary -->"
LEGACY_SUMMARY_MARKER = "<!-- planguard:summary -->"


def legacy_env_name(name: str) -> str:
    """Return the legacy PlanGuard spelling for a canonical env var name."""
    if name.startswith(CANONICAL_ENV_PREFIX):
        return LEGACY_ENV_PREFIX + name[len(CANONICAL_ENV_PREFIX) :]
    return name


def canonical_env_name(name: str) -> str:
    """Return the canonical TraceImpact spelling for either env var name."""
    if name.startswith(LEGACY_ENV_PREFIX):
        return CANONICAL_ENV_PREFIX + name[len(LEGACY_ENV_PREFIX) :]
    return name


def env_lookup(name: str, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Look up an env var, preferring TraceImpact over its PlanGuard alias.

    Both spellings are accepted for variables with the ``TRACEIMPACT_`` /
    ``PLANGUARD_`` prefix. A non-empty canonical value always wins; a missing
    or empty canonical value falls back to the legacy spelling. Non-prefixed
    variables behave like a normal mapping lookup.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    if not name.startswith(CANONICAL_ENV_PREFIX):
        if not name.startswith(LEGACY_ENV_PREFIX):
            return source.get(name)
        canonical = canonical_env_name(name)
        legacy = name
    else:
        canonical = name
        legacy = legacy_env_name(name)

    if canonical in source and source.get(canonical) not in (None, ""):
        return source[canonical]
    if legacy in source and source.get(legacy) not in (None, ""):
        return source[legacy]
    if canonical in source:
        return source[canonical]
    if legacy in source:
        return source[legacy]
    return None


def env_candidates(names: tuple[str, ...], env: Optional[Mapping[str, str]] = None) -> list[tuple[str, str]]:
    """Return ``(var_name, value)`` pairs in canonical-then-legacy priority.

    ``names`` contains canonical TraceImpact names (or non-prefixed names).
    Each prefixed name also considers its PlanGuard alias immediately after the
    canonical spelling. Duplicate variable names are yielded once.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    seen: set[str] = set()
    found: list[tuple[str, str]] = []
    for name in names:
        aliases = [name]
        if name.startswith(CANONICAL_ENV_PREFIX):
            aliases.append(legacy_env_name(name))
        for alias in aliases:
            if alias in seen:
                continue
            seen.add(alias)
            value = source.get(alias)
            if value not in (None, ""):
                found.append((alias, value))
    return found


def is_legacy_config_path(path: Optional[str | Path]) -> bool:
    if path is None:
        return False
    return Path(path).name in LEGACY_CONFIG_FILENAMES


def canonical_config_path_for(legacy_name: str) -> str:
    """Map a legacy config filename to its canonical TraceImpact name."""
    mapping = {
        "planguard.yml": "traceimpact.yml",
        "planguard.yaml": "traceimpact.yaml",
        ".planguard.yml": ".traceimpact.yml",
        ".planguard.yaml": ".traceimpact.yaml",
    }
    return mapping[legacy_name]


def comment_markers(marker: str) -> tuple[str, ...]:
    """Return all markers used to find an existing summary comment for update."""
    markers = [marker]
    if marker == CANONICAL_SUMMARY_MARKER and LEGACY_SUMMARY_MARKER not in markers:
        markers.append(LEGACY_SUMMARY_MARKER)
    return tuple(markers)


__all__ = [
    "CANONICAL_CONFIG_FILENAMES",
    "CANONICAL_ENV_PREFIX",
    "CANONICAL_METADATA_DIR",
    "CANONICAL_METADATA_PATH",
    "CANONICAL_SUMMARY_MARKER",
    "LEGACY_CONFIG_FILENAMES",
    "LEGACY_ENV_PREFIX",
    "LEGACY_METADATA_DIR",
    "LEGACY_METADATA_PATH",
    "LEGACY_SUMMARY_MARKER",
    "canonical_config_path_for",
    "canonical_env_name",
    "comment_markers",
    "env_candidates",
    "env_lookup",
    "is_legacy_config_path",
    "legacy_env_name",
]
