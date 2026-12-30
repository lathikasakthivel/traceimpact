"""Named, reproducible benchmark profiles.

A profile bundles the sampling policy (iterations, warm-up, cache reset and
outlier trimming) so that ``traceimpact benchmark --label main`` can be repeated
with the same measurement policy. Profiles are intentionally explicit about
their limits:

* ``warm`` uses the configured warm-up iterations and keeps the connection
  session (and PostgreSQL shared buffers) warm between samples.
* ``cold`` issues ``DISCARD ALL`` before a query's warm-up to reset session
  state and cached plans. It is a *session-cold* approximation: PostgreSQL
  shared buffers and the operating-system page cache are deliberately not
  flushed, so this is not equivalent to a database restart or ``pg_drop_caches``.
"""

from __future__ import annotations

from dataclasses import dataclass

from traceimpact.errors import ConfigurationError

CACHE_MODES = ("warm", "cold")
_CACHE_ALIASES = {"warm": "warm", "cold": "cold", "session_cold": "cold", "session-cold": "cold"}


@dataclass(frozen=True)
class BenchmarkProfile:
    name: str
    description: str
    iterations: int
    warmup: int
    cache_mode: str = "warm"
    trim_outliers: bool = True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "iterations": self.iterations,
            "warmup": self.warmup,
            "cache_mode": self.cache_mode,
            "trim_outliers": self.trim_outliers,
        }


PROFILES: dict[str, BenchmarkProfile] = {
    "quick": BenchmarkProfile(
        name="quick",
        description="Fast smoke profile: 5 measured iterations with 1 warm-up. Suitable for local checks, not for statistical confidence.",
        iterations=5,
        warmup=1,
    ),
    "standard": BenchmarkProfile(
        name="standard",
        description="Default reproducible profile: 20 measured iterations with 3 warm-up iterations.",
        iterations=20,
        warmup=3,
    ),
    "thorough": BenchmarkProfile(
        name="thorough",
        description="High-confidence profile: 50 measured iterations with 10 warm-up iterations.",
        iterations=50,
        warmup=10,
    ),
}


def normalize_cache_mode(value: str) -> str:
    key = str(value or "warm").strip().lower()
    normalized = _CACHE_ALIASES.get(key)
    if normalized is None:
        raise ConfigurationError(
            f"Unknown benchmark cache_mode '{value}'.",
            hint=f"Use one of: {', '.join(CACHE_MODES)}.",
        )
    return normalized


def get_profile(name: str) -> BenchmarkProfile:
    key = str(name or "standard").strip().lower()
    profile = PROFILES.get(key)
    if profile is None:
        raise ConfigurationError(
            f"Unknown benchmark profile '{name}'.",
            hint=f"Use one of: {', '.join(sorted(PROFILES))}.",
        )
    return profile


def list_profiles() -> list[str]:
    return list(PROFILES)


def profile_summary() -> dict[str, dict]:
    return {name: profile.to_dict() for name, profile in PROFILES.items()}

__all__ = [
    "CACHE_MODES",
    "BenchmarkProfile",
    "PROFILES",
    "get_profile",
    "list_profiles",
    "normalize_cache_mode",
    "profile_summary",
]
