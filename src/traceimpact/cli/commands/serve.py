"""``traceimpact serve`` — optional local REST API."""

from __future__ import annotations

import ipaddress
import os

import click

from traceimpact.cli.helpers import console
from traceimpact.errors import ConfigurationError

_MIN_REMOTE_TOKEN_LENGTH = 16


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().strip("[]").lower()
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


@click.command("serve")
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to traceimpact.yml.")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind address; loopback only unless --allow-remote is passed.")
@click.option("--port", type=int, default=8765, show_default=True)
@click.option("--reload", is_flag=True, help="Auto-reload on code changes (development).")
@click.option(
    "--allow-remote",
    is_flag=True,
    help="Permit a non-loopback bind; requires TRACEIMPACT_API_TOKEN (16+ chars).",
)
@click.option(
    "--allow-origin",
    "allow_origins",
    multiple=True,
    help="Explicit browser origin allowed by CORS (repeatable; wildcard rejected).",
)
@click.option("--docs/--no-docs", "docs", default=None, help="Enable or disable /docs, /redoc and /openapi.json.")
def serve_cmd(config_path, host, port, reload, allow_remote, allow_origins, docs) -> None:
    """Start the TraceImpact REST API (requires the 'api' extra).

    Binds to 127.0.0.1 by default with no remote exposure. --host 0.0.0.0 or
    any non-loopback address is refused unless --allow-remote is also passed,
    and remote mode requires TRACEIMPACT_API_TOKEN (sent as
    ``Authorization: Bearer <token>``). Set TRACEIMPACT_API_TOKEN in local
    mode too to protect the API on localhost.
    """
    loopback = _is_loopback_host(host)
    if not loopback and not allow_remote:
        raise ConfigurationError(
            f"Refusing to bind the TraceImpact API to non-loopback host '{host}' without --allow-remote.",
            hint="Use --host 127.0.0.1 for local use, or pass --allow-remote with TRACEIMPACT_API_TOKEN set.",
        )
    token = (os.environ.get("TRACEIMPACT_API_TOKEN") or "").strip()
    if token and len(token) < _MIN_REMOTE_TOKEN_LENGTH:
        raise ConfigurationError(
            f"TRACEIMPACT_API_TOKEN must be at least {_MIN_REMOTE_TOKEN_LENGTH} characters.",
            hint="Generate a long random token, for example: python -c \"import secrets; print(secrets.token_urlsafe(32))\"",
        )
    if not loopback and not token:
        raise ConfigurationError(
            "Remote API access requires bearer-token authentication.",
            hint="Set TRACEIMPACT_API_TOKEN (16+ characters) before using --allow-remote.",
        )
    enabled_docs = loopback if docs is None else bool(docs)
    if loopback:
        allowed_hosts = sorted(
            {"localhost", "127.0.0.1", "[::1]", host.strip("[]") if _is_loopback_host(host) else "localhost"}
        )
    else:
        allowed_hosts = ["*"]

    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ConfigurationError(
            "The API extra is not installed.",
            hint="Install it with: pip install 'traceimpact[api]'",
        ) from exc
    from traceimpact.api.app import create_app

    app = create_app(
        config_path=config_path,
        api_token=token or None,
        require_auth=not loopback,
        enable_docs=enabled_docs,
        cors_origins=list(allow_origins) or None,
        allowed_hosts=allowed_hosts,
    )
    display_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    mode_note = " [yellow]remote access enabled (bearer token required)[/yellow]" if not loopback else (
        " [dim](bearer token required)[/dim]" if token else " [dim](localhost only; no auth token set)[/dim]"
    )
    docs_note = " [dim](docs: /docs)[/dim]" if enabled_docs else ""
    console.print(
        f"[green]TraceImpact API listening on[/green] http://{display_host}:{port}"
        f"{mode_note}{docs_note}"
    )
    uvicorn.run(app, host=host, port=port, log_level="info")
