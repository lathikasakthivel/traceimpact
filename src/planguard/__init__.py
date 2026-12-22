"""PlanGuard — PostgreSQL Performance Engineering Platform.

PlanGuard connects application code changes to database performance
consequences: it analyses SQL and execution plans, benchmarks queries in
controlled environments, versions baselines, detects regressions and gates
CI/CD pipelines.
"""

from planguard.version import __version__

__all__ = ["__version__"]
