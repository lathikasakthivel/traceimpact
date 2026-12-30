"""Allow ``python -m planguard`` as a deprecated TraceImpact entry point."""

from __future__ import annotations

import sys

from traceimpact.cli.main import legacy_main


if __name__ == "__main__":
    sys.exit(legacy_main())
