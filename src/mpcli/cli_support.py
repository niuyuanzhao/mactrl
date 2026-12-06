"""Shared Typer options and result rendering for machine subcommands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from mpcore.resource import ManifestError
from mpcli.manifest import PlatformProfile, load_profile
from mpcli.phases import PHASES, PhaseResult, run_phase_spec

ProfilePath = Annotated[Path, typer.Option(
    "--profile", envvar=["MACTRL_PROFILE", "MACCTL_PROFILE"],
    help="Path to the YAML, JSON, or TOML profile (default: $MACTRL_PROFILE).")]
JsonFlag = Annotated[bool, typer.Option("--json", help="Emit machine-readable JSON.")]
DryRunFlag = Annotated[bool, typer.Option("--dry-run", help="Report the actions without performing them.")]
PASSTHROUGH = {"allow_extra_args": True, "ignore_unknown_options": True}


def runner_from(ctx: typer.Context) -> Any:
    """Return the injected test runner (Typer `obj`), or None for the system runner."""
    return ctx.find_root().obj


def fail(message: str, *, json_output: bool = False, code: int = 2) -> NoReturn:
    """Print an error and exit."""
    if json_output:
        typer.echo(json.dumps({"error": message}))
    else:
        typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code)


def load_or_exit(path: Path, *, json_output: bool = False) -> PlatformProfile:
    """Load the profile or exit 2 with the validation message."""
    try:
        return load_profile(path)
    except (ManifestError, OSError, ValueError) as exc:
        fail(str(exc), json_output=json_output)


def echo_result(result: PhaseResult, *, json_output: bool = False, dry_run: bool = False) -> None:
    """Render one phase result."""
    if json_output:
        typer.echo(json.dumps(result.model_dump(mode="json")))
        return
    for action in result.actions:
        typer.echo(f"{'would ' if dry_run else ''}{action}")
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    if result.failed:
        typer.echo(f"{result.name}: {result.status}: {result.message}", err=True)
    elif result.message:
        typer.echo(result.message)


def exit_for(result: PhaseResult) -> None:
    """Exit with the phase's code when it failed."""
    if result.failed:
        raise typer.Exit(result.exit_code or 1)


def run_named_phase(ctx: typer.Context, profile_path: Path, name: str, *, dry_run: bool = False,
                    json_output: bool = False) -> PhaseResult:
    """Run one registry phase as a standalone command, render it, and exit nonzero on failure."""
    spec = next((spec for spec in PHASES if spec.name == name), None)
    if spec is None:
        fail(f"Unknown phase {name!r}.", json_output=json_output)
    profile = load_or_exit(profile_path, json_output=json_output)
    result = run_phase_spec(spec, profile, dry_run=dry_run, runner=runner_from(ctx))
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)
    return result
