"""TraceImpact command-line interface entry point."""

from __future__ import annotations

import sys
from typing import Optional

import click

from traceimpact.cli.commands.baseline import baseline_group
from traceimpact.cli.commands.check import check_cmd
from traceimpact.cli.commands.code import code_group
from traceimpact.cli.commands.core import (
    analyze_cmd,
    benchmark_cmd,
    compare_cmd,
    doctor_cmd,
    gate_cmd,
    init_cmd,
    report_cmd,
    version_cmd,
)
from traceimpact.cli.commands.drift import drift_cmd
from traceimpact.cli.commands.impact import impact_group
from traceimpact.cli.commands.index import index_group
from traceimpact.cli.commands.migrate import migrate_cmd
from traceimpact.cli.commands.runtime import runtime_group
from traceimpact.cli.commands.scan import scan_cmd
from traceimpact.cli.commands.serve import serve_cmd
from traceimpact.cli.commands.verify import verify_cmd
from traceimpact.cli.commands.workload import workload_group
from traceimpact.errors import TraceImpactError
from traceimpact.version import __version__


class TraceImpactGroup(click.Group):
    """Click group that renders domain errors with hints and stable exit codes."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except TraceImpactError as exc:
            # Errors go to stderr so machine-readable stdout (for example
            # ``gate --format json`` or a failing runtime gate) stays valid.
            click.echo(f"Error: {exc.message}", err=True)
            if exc.hint:
                click.echo(f"Hint: {exc.hint}", err=True)
            if getattr(exc, "findings", None):
                click.echo(
                    f"{len(exc.findings)} regression finding(s) caused the failure.",
                    err=True,
                )
            ctx.exit(exc.exit_code)
        except click.exceptions.Exit:
            raise
        except click.ClickException:
            raise
        except KeyboardInterrupt:
            click.echo("Interrupted.", err=True)
            ctx.exit(130)


@click.group(cls=TraceImpactGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, "--version", "-V", prog_name="traceimpact")
def cli() -> None:
    """TraceImpact — PostgreSQL performance engineering: plans, benchmarks, regressions and CI gates."""


cli.add_command(init_cmd)
cli.add_command(migrate_cmd)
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


def _run(argv: Optional[list[str]], prog_name: str) -> int:
    try:
        cli.main(args=argv, prog_name=prog_name, standalone_mode=False)
        return 0
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except SystemExit as exc:  # --help / --version
        return int(exc.code) if isinstance(exc.code, int) else 0
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code


def main(argv: Optional[list[str]] = None) -> int:
    """Programmatic entry point (returns the process exit code)."""
    return _run(argv, "traceimpact")


def legacy_main(argv: Optional[list[str]] = None) -> int:
    """Deprecated ``planguard`` console-script alias for TraceImpact."""
    sys.stderr.write("Warning: 'planguard' is deprecated; use 'traceimpact' instead.\n")
    return _run(argv, "planguard")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
