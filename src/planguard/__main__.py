"""Allow ``python -m planguard`` as an alternative to the console script."""

from __future__ import annotations

from planguard.cli.main import cli

if __name__ == "__main__":  # pragma: no cover
    cli()
