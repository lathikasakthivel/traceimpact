"""TraceImpact — PostgreSQL Performance Engineering Platform.

TraceImpact connects application code changes to database performance
consequences: it analyses SQL and execution plans, benchmarks queries in
controlled environments, versions baselines, detects regressions and gates
CI/CD pipelines.
"""

from traceimpact.version import __version__

__all__ = ["__version__"]
