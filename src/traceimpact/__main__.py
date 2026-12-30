"""Allow ``python -m traceimpact`` as an alternative to the console script."""

from __future__ import annotations

from traceimpact.cli.main import cli

if __name__ == "__main__":  # pragma: no cover
    cli()
