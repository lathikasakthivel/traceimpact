"""``planguard serve`` — optional local REST API."""

from __future__ import annotations

import click

from planguard.cli.helpers import console
from planguard.errors import ConfigurationError


@click.command("serve")
@click.option("--config", "config_path", type=click.Path(), default=None, help="Path to planguard.yml.")
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", type=int, default=8765, show_default=True)
@click.option("--reload", is_flag=True, help="Auto-reload on code changes (development).")
def serve_cmd(config_path, host, port, reload) -> None:
    """Start the local PlanGuard REST API (requires the 'api' extra)."""
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise ConfigurationError(
            "The API extra is not installed.",
            hint="Install it with: pip install 'planguard[api]'",
        ) from exc
    from planguard.api.app import create_app

    console.print(f"[green]PlanGuard API listening on[/green] http://{host}:{port}  [dim](docs: /docs)[/dim]")
    app = create_app(config_path=config_path)
    uvicorn.run(app, host=host, port=port, log_level="info")
