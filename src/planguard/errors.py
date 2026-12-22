"""Domain error hierarchy for PlanGuard.

All errors raised deliberately by PlanGuard derive from :class:`PlanGuardError`
so the CLI can render friendly messages and choose exit codes.
"""

from __future__ import annotations


class PlanGuardError(Exception):
    """Base class for all PlanGuard domain errors."""

    exit_code: int = 1

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message}\nHint: {self.hint}"
        return self.message


class ConfigurationError(PlanGuardError):
    """Invalid or missing configuration."""

    exit_code = 2


class ConnectionError(PlanGuardError):  # noqa: A001 - domain-specific name
    """Could not connect to a database."""

    exit_code = 3


class AdapterError(PlanGuardError):
    """A database adapter operation failed."""

    exit_code = 4


class UnsupportedDatabaseError(AdapterError):
    """The requested database adapter/dialect is not supported."""


class PlanParseError(PlanGuardError):
    """Could not parse a PostgreSQL execution plan."""

    exit_code = 5


class SqlParseError(PlanGuardError):
    """Could not parse SQL."""

    exit_code = 5


class BenchmarkError(PlanGuardError):
    """A benchmark could not be executed."""

    exit_code = 6


class IsolationError(PlanGuardError):
    """Could not create or tear down an isolated benchmark database."""

    exit_code = 7


class StorageError(PlanGuardError):
    """Metadata store operation failed."""

    exit_code = 8


class RegressionDetected(PlanGuardError):
    """Raised by the gate when regressions exceed the configured policy."""

    exit_code = 10

    def __init__(self, message: str, findings: list | None = None) -> None:
        super().__init__(message)
        self.findings = findings or []
