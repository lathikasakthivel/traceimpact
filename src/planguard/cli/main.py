"""PlanGuard command-line interface entry point."""

from __future__ import annotations

import sys
from typing import Optional

import click
from rich.markup import escape

from planguard.cli.commands.baseline import baseline_group
from planguard.cli.commands.check import check_cmd
from planguard.cli.commands.code import code_group
from planguard.cli.commands.core import (
    analyze_cmd,
    benchmark_cmd,
    compare_cmd,
    doctor_cmd,
    gate_cmd,
    init_cmd,
    report_cmd,
    version_cmd,
)
from planguard.cli.commands.drift import drift_cmd
from planguard.cli.commands.impact import impact_group
from planguard.cli.commands.index import index_group
from planguard.cli.commands.runtime import runtime_group
from planguard.cli.commands.scan import scan_cmd
from planguard.cli.commands.serve import serve_cmd
from planguard.cli.commands.verify import verify_cmd
from planguard.cli.commands.workload import workload_group
from planguard.cli.helpers import console
from planguard.errors import PlanGuardError
from planguard.version import __version__


class PlanGuardGroup(click.Group):
    """Click group that renders domain errors with hints and stable exit codes."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except PlanGuardError as exc:
            # Escape user/data-derived text so SQL or names containing square
            # brackets are printed literally instead of being parsed as rich markup.
            console.print(f"[bold red]Error:[/bold red] {escape(exc.message)}")
            if exc.hint:
                console.print(f"[yellow]Hint:[/yellow] {escape(exc.hint)}")
            if getattr(exc, "findings", None):
                console.print(f"[dim]{len(exc.findings)} regression finding(s) caused the failure.[/dim]")
            ctx.exit(exc.exit_code)
        except click.exceptions.Exit:
            raise
        except click.ClickException:
            raise
        except KeyboardInterrupt:
            console.print("[yellow]Interrupted.[/yellow]")
            ctx.exit(130)


@click.group(cls=PlanGuardGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "--version", "-V", prog_name="planguard")
def cli() -> None:
    """PlanGuard — PostgreSQL performance engineering: plans, benchmarks, regressions and CI gates."""


cli.add_command(init_cmd)
cli.add_command(scan_cmd)
cli.add_command(analyze_cmd)
cli.add_command(benchmark_cmd)
cli.add_command(compare_cmd)
cli.add_command(baseline_group)
cli.add_command(report_cmd)
cli.add_command(index_group)
cli.add_command(gate_cmd)
cli.add_command(check_cmd)
cli.add_command(impact_group)
cli.add_command(drift_cmd)
cli.add_command(verify_cmd)
cli.add_command(workload_group)
cli.add_command(runtime_group)
cli.add_command(code_group)
cli.add_command(serve_cmd)
cli.add_command(doctor_cmd)
cli.add_command(version_cmd)


def main(argv: Optional[list[str]] = None) -> int:
    """Programmatic entry point (returns the process exit code)."""
    try:
        cli.main(args=argv, prog_name="planguard", standalone_mode=False)
        return 0
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except SystemExit as exc:  # --help / --version
        return int(exc.code) if isinstance(exc.code, int) else 0
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
