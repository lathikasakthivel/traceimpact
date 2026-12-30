"""TraceImpact runtime application performance intelligence.

Public surface:

* :class:`RuntimeRecorder` - request-scoped query observation with
  privacy-preserving defaults (normalised SQL only, no parameter values,
  opaque binding tokens).
* :func:`analyze_capture` - N+1 candidate detection, endpoint/query mapping and
  request/database correlation from a capture.
* :func:`compare_captures` - evidence-based before/after endpoint comparison.
* Capture JSON I/O and opt-in integration helpers live in submodules and are
  re-exported here for convenience.
"""

from __future__ import annotations

from traceimpact.runtime.analyzer import analyze_capture
from traceimpact.runtime.capture import (
    load_capture_file,
    resolve_capture_ref,
    write_capture,
)
from traceimpact.runtime.compare import compare_captures
from traceimpact.runtime.integrations import (
    ASGIRuntimeMiddleware,
    InstrumentedConnection,
    InstrumentedCursor,
    RuntimeMiddleware,
    django_execute_wrapper,
    django_instrumentation,
    instrument_connection,
    instrument_sqlalchemy,
)
from traceimpact.runtime.recorder import (
    RuntimeRecorder,
    recorder_from_config,
    template_path,
)

__all__ = [
    "ASGIRuntimeMiddleware",
    "InstrumentedConnection",
    "InstrumentedCursor",
    "RuntimeMiddleware",
    "RuntimeRecorder",
    "analyze_capture",
    "compare_captures",
    "django_execute_wrapper",
    "django_instrumentation",
    "instrument_connection",
    "instrument_sqlalchemy",
    "load_capture_file",
    "recorder_from_config",
    "resolve_capture_ref",
    "template_path",
    "write_capture",
]
