"""Request-scoped, privacy-preserving runtime query recording.

The recorder observes database executions inside explicit request scopes (or
from framework middleware/instrumentation hooks) and produces a serialisable
:class:`~traceimpact.models.runtime.RuntimeCapture`.

Privacy defaults baked into this module:

* SQL text is stored **only** in normalised form (literals and placeholders
  replaced). Parameters are never stored, logged or exported.
* Binding identity is an opaque HMAC token derived from raw SQL + canonical
  parameter values with a per-capture random secret that is never exported.
* Exception class names are stored, never exception messages.
* Request paths are expected to be pre-templated by the caller; source
  locations are captured only when ``capture_source=True`` and are truncated
  to a path relative to the current working directory when possible.
* Memory and output are bounded by ``max_events`` / ``max_requests`` and a
  per-statement normalised SQL length cap.

Failure isolation: every public method catches its own internal errors and
increments ``internal_errors`` in the capture metadata. Instrumentation must
never crash or slow the host application because of a recorder fault; the
application's database call and its exceptions are always left untouched.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import math
import platform
import random
import re
import secrets
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional
from uuid import UUID

import sqlglot

from traceimpact.models.runtime import (
    QueryEvent,
    RuntimeCapture,
    RuntimeCaptureMetadata,
    RuntimeRequest,
    RuntimeSource,
)
from traceimpact.sql.parser import quiet_sqlglot, redact_sql_literal

# Maximum stored normalised SQL length per event (fingerprints are computed on
# the full text first, so truncation never alters grouping).
MAX_SQL_CHARS = 4000

# Bounded cache for SQL-normalisation results. Keys are SHA-256 digests of the
# raw SQL so raw statements (which may contain literals) are not retained by
# the cache; repeated parameterised queries skip the sqlglot parse entirely.
_NORMALIZATION_CACHE_MAX = 512
_NORMALIZATION_CACHE: "OrderedDict[bytes, tuple[str, str, str]]" = OrderedDict()
_NORMALIZATION_CACHE_LOCK = threading.Lock()

_PLACEHOLDER = r"(?:%\([A-Za-z_][A-Za-z0-9_]*\)s|%s|\$\d+|\?|(?<!:):[A-Za-z_][A-Za-z0-9_]*)"
_IN_LIST_RE = re.compile(
    rf"\bIN\s*\(\s*{_PLACEHOLDER}(?:\s*,\s*{_PLACEHOLDER})*\s*\)",
    re.IGNORECASE,
)
_WORD_OR_PAREN_RE = re.compile(r"[()]|[A-Za-z_][A-Za-z0-9_]*")
_LEADING_WORD_RE = re.compile(r"^\s*\(*\s*([A-Za-z_][A-Za-z0-9_]*)")

_PACKAGE_DIR = str(Path(__file__).resolve().parent).replace("\\", "/").lower()


# ---------------------------------------------------------------------------
# Pure helpers (also used by analyzer/tests)
# ---------------------------------------------------------------------------


_DOLLAR_DELIM_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_STRING_PREFIX_RE = re.compile(r"(?:[EeBbXxNn]|[Uu]&)?'")
_NAMED_PLACEHOLDER_RE = re.compile(r"%\([A-Za-z_][A-Za-z0-9_]*\)s")
_IDENT_START_RE = re.compile(r"[A-Za-z_]")
_IDENT_CHAR_RE = re.compile(r"[A-Za-z0-9_$]")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?(?:[Ee][+-]?\d+)?")


def _consume_quoted(sql: str, start: int) -> int:
    """Return the index after a single-quoted literal starting at its quote."""
    i = start + 1
    n = len(sql)
    while i < n:
        char = sql[i]
        if char == "\\":
            # Treat backslash escapes conservatively (E'' strings); skipping
            # two characters never ends a literal early and never leaks text.
            i += 2
            continue
        if char == "'":
            if i + 1 < n and sql[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    return n


def fallback_normalize_sql(sql: str) -> str:
    """Conservative normalisation used when sqlglot cannot parse a statement.

    A character scanner removes line/block comments and replaces every literal
    (single-quoted with optional E/B/X/N/U& prefix, dollar-quoted, numeric
    including decimals/exponents) and placeholder style with ``%s``. String
    content is never copied to the output, even when it contains comment-like
    text or backslash escapes. Invalid/unterminated literals drop the rest of
    the statement rather than risk exposing their content.
    """
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        char = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # -- line comment
        if char == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] not in "\r\n":
                i += 1
            out.append(" ")
            continue
        # Nested /* block comment */
        if char == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth:
                if sql[i : i + 2] == "/*":
                    depth += 1
                    i += 2
                elif sql[i : i + 2] == "*/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
            continue
        # $tag$...$tag$ or $$...$$ dollar-quoted literal (before $1).
        if char == "$":
            delimiter = _DOLLAR_DELIM_RE.match(sql, i)
            if delimiter is not None:
                tag = delimiter.group(0)
                end = sql.find(tag, delimiter.end())
                out.append(" %s ")
                if end == -1:
                    i = n  # unterminated: drop the remainder
                else:
                    i = end + len(tag)
                continue
            positional = re.match(r"\$\d+", sql[i:])
            if positional is not None:
                out.append("%s")
                i += len(positional.group(0))
                continue
            out.append(char)
            i += 1
            continue
        # Single-quoted literal with optional Postgres prefix (E'', B'', U&'',
        # N'', X''). Check before identifier handling so the prefix is not kept.
        if char in "EeBbXxNnUu" or char == "'":
            prefix = _STRING_PREFIX_RE.match(sql, i)
            if prefix is not None:
                quote_index = prefix.end() - 1
                i = _consume_quoted(sql, quote_index)
                out.append(" %s ")
                continue
        # %s / %(name)s placeholders
        if char == "%":
            named = _NAMED_PLACEHOLDER_RE.match(sql, i)
            if named is not None:
                out.append("%s")
                i = named.end()
                continue
            if nxt == "s":
                out.append("%s")
                i += 2
                continue
            out.append(char)
            i += 1
            continue
        if char == "?":
            out.append("%s")
            i += 1
            continue
        if char == ":":
            if i > 0 and sql[i - 1] == ":":
                out.append(char)  # preserve :: cast suffix
                i += 1
                continue
            if nxt and _IDENT_START_RE.match(nxt):
                i += 2
                while i < n and _IDENT_CHAR_RE.match(sql[i]):
                    i += 1
                out.append("%s")
                continue
            out.append(char)
            i += 1
            continue
        # Double-quoted identifiers are names, not values; copy verbatim.
        if char == '"':
            j = i + 1
            while j < n:
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    j += 1
                    break
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if _IDENT_START_RE.match(char):
            j = i + 1
            while j < n and _IDENT_CHAR_RE.match(sql[j]):
                j += 1
            out.append(sql[i:j])
            i = j
            continue
        if char.isdigit():
            number = _NUMBER_RE.match(sql, i)
            if number is not None:
                out.append(" %s ")
                i = number.end()
                continue
        out.append(char)
        i += 1
    text = re.sub(r"\s+", " ", "".join(out)).strip().lower()
    return text


def collapse_in_lists(normalized_sql: str) -> str:
    """Collapse ``IN (%s, %s, ...)`` list cardinality to ``IN (%s)``."""
    return _IN_LIST_RE.sub("IN (%s)", normalized_sql)


def shape_key_for_normalized(normalized_sql: str) -> str:
    """Canonical query-shape key derived from normalised SQL only."""
    return collapse_in_lists(normalized_sql.strip())


def shape_key_for_sql(sql: str) -> str:
    try:
        return shape_key_for_normalized(_normalize_strict(sql))
    except Exception:
        return shape_key_for_normalized(fallback_normalize_sql(sql))


def statement_type_for_normalized(normalized_sql: str) -> str:
    """Classify normalised SQL as select/insert/update/delete/other."""
    text = normalized_sql.strip()
    while text.startswith("("):
        text = text[1:].lstrip()
    match = _LEADING_WORD_RE.match(text)
    first = (match.group(1) if match else "").lower()
    if first in {"select", "insert", "update", "delete"}:
        return first
    if first == "with":
        depth = 0
        for token in _WORD_OR_PAREN_RE.finditer(text[match.end() :] if match else text):
            value = token.group(0)
            if value == "(":
                depth += 1
            elif value == ")":
                depth = max(0, depth - 1)
            elif depth == 0:
                word = value.lower()
                if word in {"select", "insert", "update", "delete"}:
                    return word
                if word in {"values", "merge"}:
                    return "other"
                # remaining depth-0 words are CTE names / AS / MATERIALIZED /
                # RECURSIVE / commas before the main statement starts.
    return "other"


def template_path(path: Optional[str]) -> Optional[str]:
    """Template volatile path segments (ids, UUIDs, long hex tokens).

    Query strings must not be passed in; callers use the parsed path only.
    Returns ``None`` for an empty path.
    """
    if not path:
        return None
    raw = path.split("?", 1)[0].split("#", 1)[0]
    if not raw.startswith("/"):
        raw = "/" + raw
    segments: list[str] = []
    for segment in raw.split("/"):
        low = segment.lower()
        if re.fullmatch(r"\d+", segment):
            segments.append("{id}")
        elif re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", low
        ):
            segments.append("{uuid}")
        elif re.fullmatch(r"[0-9a-f]{8,64}", low) and re.search(r"\d", low):
            segments.append("{hex}")
        else:
            segments.append(segment)
    templated = "/".join(segments)
    if len(templated) > 1 and templated.endswith("/"):
        templated = templated.rstrip("/") or "/"
    return templated or "/"


def _canonical_value(value: Any, depth: int = 0) -> Any:
    """Canonical, deterministic representation of a parameter value.

    Only used transiently to derive an HMAC token; never persisted. Unknown
    objects collapse to their type name (no ``repr`` / data).
    """
    if depth > 8:
        return ["depth"]
    if value is None:
        return ["null"]
    if isinstance(value, bool):
        return ["bool", value]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, float):
        if not math.isfinite(value):
            return ["float", str(value)]
        if value == 0:
            return ["float", "0.0"]
        return ["float", repr(value)]
    if isinstance(value, str):
        return ["str", value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ["bytes", hashlib.sha256(bytes(value)).hexdigest()]
    if isinstance(value, Decimal):
        return ["decimal", str(value)]
    if isinstance(value, (datetime, date, dt_time)):
        return ["temporal", value.isoformat()]
    if isinstance(value, timedelta):
        return ["timedelta", repr(value.total_seconds())]
    if isinstance(value, UUID):
        return ["uuid", str(value)]
    if isinstance(value, Enum):
        return ["enum", type(value).__name__, str(value.name)]
    if isinstance(value, Mapping):
        items = sorted(((str(k), v) for k, v in value.items()), key=lambda kv: kv[0])
        return ["map", [[k, _canonical_value(v, depth + 1)] for k, v in items]]
    if isinstance(value, (set, frozenset)):
        encoded = sorted(
            json.dumps(_canonical_value(item, depth + 1), separators=(",", ":"), sort_keys=True)
            for item in value
        )
        return ["set", encoded]
    if isinstance(value, (list, tuple)):
        # DB-API treats lists and tuples as equivalent parameter sequences.
        return ["sequence", [_canonical_value(item, depth + 1) for item in value]]
    return ["object", f"{type(value).__module__}.{type(value).__qualname__}"]


def canonical_params_json(params: Any) -> str:
    """Return a deterministic JSON encoding of ``params`` for HMAC input."""
    try:
        encoded = json.dumps(
            _canonical_value(params),
            separators=(",", ":"),
            ensure_ascii=False,
            sort_keys=False,
        )
        return encoded
    except Exception:
        return json.dumps(["object", type(params).__name__])


def parameter_count(params: Any) -> int:
    if params is None:
        return 0
    if isinstance(params, Mapping):
        return len(params)
    if isinstance(params, (list, tuple)):
        return len(params)
    return 1


def _normalize_strict(sql: str) -> str:
    """Normalise with sqlglot; on any failure use the hardened fallback.

    Unlike ``parser.normalize_sql`` this never returns sqlglot's own fallback
    output, which can leave dollar-quoted literal bodies in place.
    """
    with quiet_sqlglot():
        tree = sqlglot.parse_one(sql, read="postgres")
        if tree is None:
            raise ValueError("empty parse")
        transformed = tree.transform(redact_sql_literal)
        return transformed.sql(dialect="postgres", normalize=True, comments=False)


def _normalize_sql_safe(sql: str) -> tuple[str, str, str]:
    """Return (stored_sql, fingerprint, shape_key) for raw SQL.

    Results are cached by a digest of the raw statement in a bounded,
    thread-safe cache. Only normalised output is retained, never the raw SQL.
    """
    cache_key: Optional[bytes] = None
    try:
        cache_key = hashlib.sha256(sql.encode("utf-8", "replace")).digest()
    except Exception:
        cache_key = None
    if cache_key is not None:
        with _NORMALIZATION_CACHE_LOCK:
            cached = _NORMALIZATION_CACHE.get(cache_key)
            if cached is not None:
                _NORMALIZATION_CACHE.move_to_end(cache_key)
                return cached
    try:
        normalized = _normalize_strict(sql)
    except Exception:
        normalized = ""
    if not normalized or not normalized.strip():
        normalized = fallback_normalize_sql(sql)
    full = normalized.strip()
    fingerprint = hashlib.sha256(full.encode("utf-8")).hexdigest()[:16]
    stored = full if len(full) <= MAX_SQL_CHARS else full[:MAX_SQL_CHARS] + " ..."
    shape = shape_key_for_normalized(stored if len(full) <= MAX_SQL_CHARS else full)
    if len(shape) > MAX_SQL_CHARS:
        shape = shape[:MAX_SQL_CHARS]
    result = (stored, fingerprint, shape)
    if cache_key is not None:
        with _NORMALIZATION_CACHE_LOCK:
            _NORMALIZATION_CACHE[cache_key] = result
            _NORMALIZATION_CACHE.move_to_end(cache_key)
            while len(_NORMALIZATION_CACHE) > _NORMALIZATION_CACHE_MAX:
                _NORMALIZATION_CACHE.popitem(last=False)
    return result


def _capture_source_frame() -> Optional[RuntimeSource]:
    """Best-effort application source location (skip traceimpact/site-packages)."""
    try:
        frame = sys._getframe(2)
    except Exception:
        return None
    cwd = None
    try:
        cwd = Path.cwd().resolve()
    except Exception:
        cwd = None
    while frame is not None:
        filename = frame.f_code.co_filename or ""
        if filename and not filename.startswith("<"):
            normalized = filename.replace("\\", "/")
            low = normalized.lower()
            skip = False
            if low.startswith(_PACKAGE_DIR):
                skip = True
            elif "/site-packages/" in low or "/dist-packages/" in low:
                skip = True
            elif "/lib/python" in low or "\\lib\\python" in low:
                skip = True
            if not skip:
                display = filename
                try:
                    resolved = Path(filename).resolve()
                    if cwd is not None:
                        try:
                            display = resolved.relative_to(cwd).as_posix()
                        except ValueError:
                            display = resolved.name
                    else:
                        display = resolved.name
                except Exception:
                    display = Path(filename).name
                return RuntimeSource(
                    file=display,
                    line=int(frame.f_lineno),
                    function=frame.f_code.co_name,
                )
        frame = frame.f_back
    return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------


@dataclass
class _RequestState:
    request: RuntimeRequest
    started_monotonic: float
    sampled: bool = True
    status_code: Optional[int] = None
    closed: bool = False
    recorded: bool = False


@dataclass(frozen=True)
class RequestScope:
    """Handle yielded by :meth:`RuntimeRecorder.request`."""

    recorder: "RuntimeRecorder" = field(repr=False)
    state: _RequestState = field(repr=False)
    nested: bool = False
    null: bool = False

    @property
    def id(self) -> Optional[str]:
        return None if self.null else self.state.request.id

    @property
    def endpoint(self) -> Optional[str]:
        return None if self.null else self.state.request.endpoint

    @property
    def method(self) -> Optional[str]:
        return None if self.null else self.state.request.method

    @property
    def sampled(self) -> bool:
        return False if self.null else self.state.sampled

    def set_status(self, status_code: Optional[int]) -> None:
        if self.null:
            return
        try:
            self.state.status_code = int(status_code) if status_code is not None else None
        except Exception:
            self.recorder.note_internal_error()

    def set_endpoint(
        self,
        endpoint: Optional[str],
        *,
        source: Optional[str] = None,
        method: Optional[str] = None,
    ) -> None:
        if self.null:
            return
        try:
            state = self.state
            state.request.endpoint = endpoint or None
            if endpoint:
                state.request.endpoint_source = source or "explicit"
                state.request.mapping_source = "observed"
            else:
                state.request.endpoint_source = "unattributed"
                state.request.mapping_source = "unattributed"
            if method:
                state.request.method = str(method).upper()
        except Exception:
            self.recorder.note_internal_error()


class RuntimeRecorder:
    """Collect bounded, request-scoped query observations.

    Parameters mirror the ``runtime`` section of ``traceimpact.yml``. The
    per-capture HMAC binding secret is generated internally and never exposed.
    """

    def __init__(
        self,
        *,
        project: Optional[str] = None,
        service: str = "app",
        environment: str = "local",
        app_version: Optional[str] = None,
        git_commit: Optional[str] = None,
        git_branch: Optional[str] = None,
        framework: Optional[str] = None,
        orm: Optional[str] = None,
        driver: Optional[str] = None,
        max_events: int = 10_000,
        max_requests: int = 1_000,
        sample_rate: float = 1.0,
        sampling_seed: Any = None,
        capture_source: bool = False,
        attributes: Optional[Mapping[str, Any]] = None,
        clock: Any = None,
        auto_git: bool = True,
    ) -> None:
        if not (0.0 <= float(sample_rate) <= 1.0):
            raise ValueError("sample_rate must be between 0.0 and 1.0")
        if int(max_events) < 1:
            raise ValueError("max_events must be >= 1")
        if int(max_requests) < 1:
            raise ValueError("max_requests must be >= 1")

        self._binding_secret = secrets.token_bytes(32)
        self._lock = threading.RLock()
        self._clock = clock or time.perf_counter
        self._sample_rate = float(sample_rate)
        self._max_events = int(max_events)
        self._max_requests = int(max_requests)
        self._capture_source = bool(capture_source)
        self._auto_git = bool(auto_git)
        self._rng = random.Random(sampling_seed)
        self._current: contextvars.ContextVar[Optional[_RequestState]] = contextvars.ContextVar(
            f"traceimpact_runtime_request_{id(self)}", default=None
        )
        self._event_seq = 0
        self._requests_observed = 0
        self._requests_sampled_out = 0
        self._events_recorded = 0
        self._dropped_requests = 0
        self._dropped_events = 0
        self._internal_errors = 0
        self._finished = False

        safe_attributes: dict[str, str] = {}
        for key, value in (attributes or {}).items():
            safe_attributes[str(key)] = str(value)
        metadata = RuntimeCaptureMetadata(
            service=str(service or "app"),
            environment=str(environment or "local"),
            app_version=str(app_version) if app_version is not None else None,
            git_commit=str(git_commit) if git_commit else None,
            git_branch=str(git_branch) if git_branch else None,
            python_version=platform.python_version(),
            platform=platform.platform(),
            framework=str(framework) if framework else None,
            orm=str(orm) if orm else None,
            driver=str(driver) if driver else None,
            sample_rate=self._sample_rate,
            sampled=self._sample_rate < 1.0,
            max_events=self._max_events,
            max_requests=self._max_requests,
            capture_source=self._capture_source,
            started_at=_utcnow(),
            attributes=safe_attributes,
        )
        self._capture = RuntimeCapture(
            id="",
            project=project,
            metadata=metadata,
            requests=[],
        )

    # -- introspection -----------------------------------------------------
    @property
    def capture_id(self) -> str:
        return self._capture.id

    def note_internal_error(self) -> None:
        """Increment the isolated-internal-error counter (never raises)."""
        try:
            with self._lock:
                self._internal_errors += 1
        except Exception:
            pass

    # -- request scopes ----------------------------------------------------
    @contextmanager
    def request(
        self,
        *,
        endpoint: Optional[str] = None,
        method: Optional[str] = None,
        endpoint_source: Optional[str] = None,
        mapping_source: Optional[str] = None,
        backend: Optional[str] = None,
        status_code: Optional[int] = None,
        attributes: Optional[Mapping[str, Any]] = None,
        sample: Optional[bool] = None,
    ) -> Iterator[RequestScope]:
        """Observe one application request/operation.

        Nested scopes reuse the outer scope. Unhandled exceptions mark the
        request as errored and always propagate unchanged.
        """
        try:
            current = self._current.get()
        except Exception:
            current = None
        if current is not None and not current.closed:
            yield RequestScope(recorder=self, state=current, nested=True)
            return

        state: Optional[_RequestState] = None
        try:
            state = self._start_request(
                endpoint=endpoint,
                method=method,
                endpoint_source=endpoint_source,
                mapping_source=mapping_source,
                backend=backend,
                status_code=status_code,
                attributes=attributes,
                sample=sample,
            )
        except Exception:
            self.note_internal_error()
            state = None
        if state is None:
            yield RequestScope(recorder=self, state=_dummy_state(), null=True)
            return

        token = None
        try:
            token = self._current.set(state)
        except Exception:
            self.note_internal_error()
        try:
            yield RequestScope(recorder=self, state=state, nested=False)
        except BaseException:
            try:
                state.request.error = True
            except Exception:
                self.note_internal_error()
            raise
        finally:
            try:
                state.closed = True
                self._finish_request(state)
            except Exception:
                self.note_internal_error()
            if token is not None:
                try:
                    self._current.reset(token)
                except Exception:
                    pass

    def _start_request(
        self,
        *,
        endpoint: Optional[str],
        method: Optional[str],
        endpoint_source: Optional[str],
        mapping_source: Optional[str],
        backend: Optional[str],
        status_code: Optional[int],
        attributes: Optional[Mapping[str, Any]],
        sample: Optional[bool],
    ) -> _RequestState:
        with self._lock:
            if self._finished:
                return _dummy_state(sampled=False)
            self._requests_observed += 1
            should_sample: bool
            if sample is not None:
                should_sample = bool(sample)
            elif self._sample_rate >= 1.0:
                should_sample = True
            elif self._sample_rate <= 0.0:
                should_sample = False
            else:
                should_sample = self._rng.random() < self._sample_rate
            if not should_sample:
                self._requests_sampled_out += 1
            clean_method = str(method).upper() if method else None
            clean_endpoint = str(endpoint) if endpoint else None
            if clean_endpoint:
                src = endpoint_source if endpoint_source in {
                    "explicit",
                    "framework_route",
                    "path_template",
                } else "explicit"
                map_src = mapping_source if mapping_source in {"observed", "unattributed"} else "observed"
                if map_src == "unattributed":
                    src = "unattributed"
            else:
                src = "unattributed"
                map_src = "unattributed"
            clean_attributes: dict[str, str] = {}
            for key, value in (attributes or {}).items():
                clean_attributes[str(key)] = str(value)
            request = RuntimeRequest(
                id="req_" + uuid.uuid4().hex[:12],
                endpoint=clean_endpoint,
                method=clean_method,
                endpoint_source=src,
                mapping_source=map_src,
                status_code=int(status_code) if status_code is not None else None,
                started_at=_utcnow(),
                duration_ms=None,
                backend=str(backend) if backend else None,
                attributes=clean_attributes,
                queries=[],
            )
            state = _RequestState(
                request=request,
                started_monotonic=float(self._clock()),
                sampled=should_sample,
                status_code=int(status_code) if status_code is not None else None,
            )
            return state

    def _finish_request(self, state: _RequestState) -> None:
        with self._lock:
            if state.sampled and not state.recorded and not self._finished:
                try:
                    elapsed = (float(self._clock()) - state.started_monotonic) * 1000.0
                    state.request.duration_ms = round(max(0.0, elapsed), 3)
                except Exception:
                    state.request.duration_ms = None
                if state.status_code is not None:
                    state.request.status_code = state.status_code
                if len(self._capture.requests) >= self._max_requests:
                    self._dropped_requests += 1
                else:
                    self._capture.requests.append(state.request)
                    state.recorded = True

    # -- query observation -------------------------------------------------
    def record_query(
        self,
        sql: str,
        params: Any = None,
        *,
        duration_ms: float = 0.0,
        executemany: bool = False,
        error: Optional[BaseException] = None,
        rows: Optional[int] = None,
        orm: Optional[str] = None,
        driver: Optional[str] = None,
        source: Optional[RuntimeSource] = None,
    ) -> None:
        """Record one observed database execution (never raises)."""
        try:
            self._record_query_impl(
                sql,
                params,
                duration_ms=duration_ms,
                executemany=executemany,
                error=error,
                rows=rows,
                orm=orm,
                driver=driver,
                source=source,
            )
        except Exception:
            self.note_internal_error()

    def _record_query_impl(
        self,
        sql: Any,
        params: Any,
        *,
        duration_ms: float,
        executemany: bool,
        error: Optional[BaseException],
        rows: Optional[int],
        orm: Optional[str],
        driver: Optional[str],
        source: Optional[RuntimeSource],
    ) -> None:
        if isinstance(sql, (bytes, bytearray)):
            try:
                sql = bytes(sql).decode("utf-8", "replace")
            except Exception:
                return
        if not isinstance(sql, str) or not sql.strip():
            return
        if self._finished:
            return

        current = None
        try:
            current = self._current.get()
        except Exception:
            current = None
        scoped = current is not None and not current.closed
        if scoped and current is not None and not current.sampled:
            return

        event = self._build_event(
            sql,
            params,
            duration_ms=duration_ms,
            executemany=executemany,
            error=error,
            rows=rows,
            orm=orm,
            driver=driver,
            source=source,
        )
        with self._lock:
            if self._finished:
                return
            if self._events_recorded >= self._max_events:
                if scoped or current is None or current.closed:
                    self._dropped_events += 1
                return
            self._event_seq += 1
            event.seq = self._event_seq
            if scoped and current is not None:
                current.request.queries.append(event)
                self._events_recorded += 1
                return
            # Unscoped query: stored as a single-event unattributed request so
            # it never participates in synthetic multi-query grouping.
            self._requests_observed += 1
            sampled = False
            if self._sample_rate >= 1.0:
                sampled = True
            elif self._sample_rate > 0.0:
                sampled = self._rng.random() < self._sample_rate
            if not sampled:
                self._requests_sampled_out += 1
                return
            if len(self._capture.requests) >= self._max_requests:
                self._dropped_requests += 1
                return
            request = RuntimeRequest(
                id="req_" + uuid.uuid4().hex[:12],
                endpoint=None,
                method=None,
                endpoint_source="unattributed",
                mapping_source="unattributed",
                started_at=_utcnow(),
                duration_ms=None,
                queries=[event],
            )
            self._capture.requests.append(request)
            self._events_recorded += 1

    def _build_event(
        self,
        sql: str,
        params: Any,
        *,
        duration_ms: float,
        executemany: bool,
        error: Optional[BaseException],
        rows: Optional[int],
        orm: Optional[str],
        driver: Optional[str],
        source: Optional[RuntimeSource],
    ) -> QueryEvent:
        stored_sql, fingerprint, shape_key = _normalize_sql_safe(sql)
        canonical = canonical_params_json(params)
        material = sql.encode("utf-8", "replace") + b"\x00" + canonical.encode("utf-8", "replace")
        binding_key = hmac.new(self._binding_secret, material, hashlib.sha256).hexdigest()[:16]
        try:
            duration = float(duration_ms)
            if not math.isfinite(duration) or duration < 0:
                duration = 0.0
        except Exception:
            duration = 0.0
        if error is not None:
            status = "error"
            if isinstance(error, BaseException):
                error_type: Optional[str] = type(error).__name__
            else:
                error_type = "Error"
        else:
            status = "ok"
            error_type = None
        source_value = source
        if source_value is None and self._capture_source and status == "ok":
            source_value = _capture_source_frame()
        elif source_value is None and self._capture_source and status == "error":
            source_value = _capture_source_frame()
        safe_rows: Optional[int] = None
        if isinstance(rows, int) and not isinstance(rows, bool) and rows >= 0:
            safe_rows = rows
        return QueryEvent(
            seq=0,
            sql=stored_sql,
            fingerprint=fingerprint,
            shape_key=shape_key,
            statement_type=statement_type_for_normalized(stored_sql),
            bindings=parameter_count(params),
            binding_key=binding_key,
            executemany=bool(executemany),
            duration_ms=round(duration, 3),
            rows=safe_rows,
            status=status,
            error_type=error_type,
            source=source_value,
            orm=str(orm) if orm else None,
            driver=str(driver) if driver else None,
        )

    # -- completion --------------------------------------------------------
    def finish(self) -> RuntimeCapture:
        """Finalise and return a deep copy of the capture (idempotent)."""
        try:
            with self._lock:
                if not self._finished:
                    self._finished = True
                    metadata = self._capture.metadata
                    metadata.finished_at = _utcnow()
                    metadata.requests_observed = self._requests_observed
                    metadata.requests_sampled_out = self._requests_sampled_out
                    metadata.events_recorded = sum(len(r.queries) for r in self._capture.requests)
                    metadata.dropped_requests = self._dropped_requests
                    metadata.dropped_events = self._dropped_events
                    metadata.internal_errors = self._internal_errors
                    metadata.truncated = bool(self._dropped_requests or self._dropped_events)
                    metadata.sampled = bool(
                        self._sample_rate < 1.0 or self._requests_sampled_out > 0
                    )
                    if not self._capture.id:
                        self._capture.id = "rtc_" + uuid.uuid4().hex[:12]
                    if self._auto_git and not metadata.git_commit:
                        try:
                            from traceimpact.git_utils import current_commit, current_branch

                            metadata.git_commit = current_commit()
                            if not metadata.git_branch:
                                metadata.git_branch = current_branch()
                        except Exception:
                            pass
                return self._capture.model_copy(deep=True)
        except Exception:
            self.note_internal_error()
            try:
                return self._capture.model_copy(deep=True)
            except Exception:
                return RuntimeCapture(
                    id="rtc_error",
                    metadata=RuntimeCaptureMetadata(service="app", environment="local"),
                    requests=[],
                )


def _dummy_state(*, sampled: bool = False) -> _RequestState:
    return _RequestState(
        request=RuntimeRequest(
            id="req_disabled",
            endpoint_source="unattributed",
            mapping_source="unattributed",
            started_at=_utcnow(),
        ),
        started_monotonic=0.0,
        sampled=sampled,
        closed=True,
    )


def recorder_from_config(
    config: Any,
    *,
    service: Optional[str] = None,
    environment: Optional[str] = None,
    orm: Optional[str] = None,
    driver: Optional[str] = None,
    framework: Optional[str] = None,
    **kwargs: Any,
) -> RuntimeRecorder:
    """Create a recorder using the ``runtime`` section of a Config object."""
    runtime = config.runtime
    project = getattr(config, "project", None)
    return RuntimeRecorder(
        project=project,
        service=service or runtime.service,
        environment=environment or runtime.environment,
        orm=orm,
        driver=driver,
        framework=framework,
        max_events=runtime.max_events,
        max_requests=runtime.max_requests,
        sample_rate=runtime.sample_rate,
        capture_source=runtime.capture_source,
        **kwargs,
    )


__all__ = [
    "MAX_SQL_CHARS",
    "RequestScope",
    "RuntimeRecorder",
    "canonical_params_json",
    "collapse_in_lists",
    "fallback_normalize_sql",
    "parameter_count",
    "recorder_from_config",
    "shape_key_for_normalized",
    "shape_key_for_sql",
    "statement_type_for_normalized",
    "template_path",
]
