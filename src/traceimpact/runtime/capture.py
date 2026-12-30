"""Reading/writing runtime capture JSON files and resolving capture references.

Writes are atomic (temporary file + replace) and best-effort owner-only on
POSIX. Reads validate against the :class:`RuntimeCapture` schema and turn
missing/invalid input into :class:`ConfigurationError` (CLI exit code 2).
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Callable, Optional

from traceimpact.errors import ConfigurationError, StorageError
from traceimpact.models.runtime import RuntimeCapture


def write_capture(capture: RuntimeCapture, path: str | Path) -> Path:
    """Write a capture as UTF-8 JSON (atomically, bounded by its own limits)."""
    target = Path(path)
    temp: Optional[Path] = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = capture.model_dump_json(indent=2) + "\n"
        temp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        temp.write_text(payload, encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
        os.replace(temp, target)
        temp = None
        if os.name != "nt":
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        return target
    except (OSError, ValueError) as exc:
        raise StorageError(
            f"Could not write runtime capture to {target}: {exc}",
            hint="Check that the target directory is writable and the path is valid.",
        ) from exc
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass


def load_capture_file(path: str | Path) -> RuntimeCapture:
    """Load and validate a capture JSON file from disk."""
    target = Path(path)
    if not target.exists():
        raise ConfigurationError(
            f"Runtime capture not found: {target}",
            hint="Pass a capture JSON path or a stored:LABEL reference.",
        )
    if target.is_dir():
        raise ConfigurationError(f"Runtime capture path is a directory: {target}")
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigurationError(f"Could not read runtime capture {target}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigurationError(f"Runtime capture is not valid UTF-8: {target}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"Invalid runtime capture JSON in {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError(
            f"Invalid runtime capture in {target}: top-level JSON value must be an object."
        )
    try:
        return RuntimeCapture.model_validate(raw)
    except Exception as exc:  # pydantic.ValidationError
        raise ConfigurationError(f"Invalid runtime capture in {target}: {exc}") from exc


def resolve_capture_ref(
    ref: str,
    *,
    get_stored: Optional[Callable[[str], Optional[RuntimeCapture]]] = None,
) -> RuntimeCapture:
    """Load a capture from a file path or a ``stored:LABEL`` reference."""
    if ref.startswith("stored:"):
        label = ref[len("stored:") :].strip()
        if not label:
            raise ConfigurationError(
                "Empty label in stored capture reference.",
                hint="Use stored:LABEL where LABEL was saved with 'runtime analyze --save-label LABEL'.",
            )
        if get_stored is None:
            raise ConfigurationError("Stored capture references require a metadata store.")
        capture = get_stored(label)
        if capture is None:
            raise ConfigurationError(
                f"No stored runtime capture with label '{label}'.",
                hint="Save a capture first: traceimpact runtime analyze CAPTURE --save-label LABEL.",
            )
        return capture
    return load_capture_file(ref)


__all__ = ["load_capture_file", "resolve_capture_ref", "write_capture"]
