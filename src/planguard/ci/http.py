"""Shared stdlib HTTP transport for CI providers (no SDK dependency)."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

HttpTransport = Callable[[str, str, dict[str, str], Optional[dict[str, Any]]], tuple[int, dict[str, Any]]]


def _origin(url: str) -> tuple[str, str, Optional[int]]:
    parsed = urlparse.urlsplit(url)
    port = parsed.port
    if port is None:
        port = 443 if parsed.scheme.lower() == "https" else 80 if parsed.scheme.lower() == "http" else None
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


class _SameOriginRedirectHandler(urlrequest.HTTPRedirectHandler):
    """Refuse cross-origin redirects so auth headers are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(req.full_url) != _origin(newurl):
            raise urlerror.HTTPError(req.full_url, code, "cross-origin redirect refused", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request: urlrequest.Request, timeout: float):
    opener = urlrequest.build_opener(_SameOriginRedirectHandler())
    return opener.open(request, timeout=timeout)


def default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: Optional[dict[str, Any]],
    *,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    request = urlrequest.Request(url, data=data, headers=headers, method=method)
    try:
        with _open_url(request, timeout) as response:  # noqa: S310 - configured API host
            raw = response.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw}
            return int(response.status), body if isinstance(body, dict) else {"data": body}
    except urlerror.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"message": raw}
        return int(exc.code), body if isinstance(body, dict) else {"message": raw}
    except (urlerror.URLError, OSError, ValueError) as exc:
        return 0, {"message": str(exc)}


def redact_secret(value: Any, secret: Optional[str]) -> Any:
    """Recursively replace a configured secret in provider error payloads."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, list):
        return [redact_secret(item, secret) for item in value]
    if isinstance(value, dict):
        return {key: redact_secret(item, secret) for key, item in value.items()}
    return value


def error_detail(status: int, body: dict[str, Any]) -> str:
    message = body.get("message") if isinstance(body, dict) else None
    if isinstance(message, dict):
        message = message.get("error") or json.dumps(message)
    if status == 0:
        return f"network error: {message or 'request failed'}"
    if message:
        return f"HTTP {status}: {message}"
    return f"HTTP {status}"


__all__ = ["HttpTransport", "default_transport", "error_detail", "redact_secret"]
