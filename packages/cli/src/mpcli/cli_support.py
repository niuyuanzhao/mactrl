"""Shared Typer options and result rendering for machine subcommands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from mpcore.resource import ManifestError
from mpcli.manifest import PlatformProfile, load_profile
from mpcli.phases import PHASES, PhaseResult, run_phase_spec


def resolve_profile_from_config_dir(config_dir: Path | str) -> Path | None:
    """Resolve a profile file inside a user-chosen config directory (Q2 contract).

    Checks `<dir>/profiles/workstation.yaml`, `<dir>/workstation.yaml`, `<dir>/profile.yaml`,
    `<dir>/profiles/profile.yaml`, a single YAML file under `<dir>/profiles/` or `<dir>/`,
    or `<config_dir>` itself when a file path is passed.
    """
    base = Path(config_dir).expanduser()
    if base.is_file():
        return base
    if not base.is_dir():
        return None
    for candidate in (
        base / "profiles" / "workstation.yaml",
        base / "profiles" / "workstation.yml",
        base / "workstation.yaml",
        base / "workstation.yml",
        base / "profile.yaml",
        base / "profile.yml",
        base / "profiles" / "profile.yaml",
        base / "profiles" / "profile.yml",
    ):
        if candidate.is_file():
            return candidate
    profiles_dir = base / "profiles"
    if profiles_dir.is_dir():
        yamls = sorted(p for p in profiles_dir.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml"))
        if len(yamls) == 1:
            return yamls[0]
    direct_yamls = sorted(p for p in base.iterdir() if p.is_file() and p.suffix.lower() in (".yaml", ".yml"))
    if len(direct_yamls) == 1:
        return direct_yamls[0]
    return None


def _default_profile_from_env() -> Path | None:
    for key in ("MACTRL_PROFILE", "MACCTL_PROFILE"):
        raw = (os.environ.get(key) or "").strip()
        if raw:
            return Path(raw).expanduser()
    cfg = (os.environ.get("MACTRL_CONFIG_DIR") or "").strip()
    if cfg:
        return resolve_profile_from_config_dir(cfg)
    return None


def resolve_profile_arg(
    profile: Path | None,
    config_dir: Path | None = None,
    *,
    json_output: bool = False,
) -> Path:
    """Resolve the active profile with strict precedence: `--profile` > `--config` > `$MACTRL_PROFILE` > `$MACTRL_CONFIG_DIR`."""
    if profile is not None:
        return profile
    if config_dir is not None:
        resolved = resolve_profile_from_config_dir(config_dir)
        if resolved is None:
            fail(f"No profile YAML found in config directory {config_dir}.", json_output=json_output)
        return resolved
    from_env = _default_profile_from_env()
    if from_env is not None:
        return from_env
    fail("Set MACTRL_PROFILE or MACTRL_CONFIG_DIR, or pass --profile / --config.", json_output=json_output)


OptionalProfilePath = Annotated[Path | None, typer.Option(
    "--profile",
    help="Path to the YAML, JSON, or TOML profile (default: $MACTRL_PROFILE or $MACTRL_CONFIG_DIR).")]
ConfigDirOption = Annotated[Path | None, typer.Option(
    "--config",
    help="User-chosen configuration directory containing profile.yaml, workstation.yaml, or profiles/*.yaml.")]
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


def invoke_phase_command(
    ctx: typer.Context, profile: Path | None, config_dir: Path | None, phase_fn: Any, *,
    dry_run: bool = False, json_output: bool = False, pass_profile_path: bool = False,
    require_profile: bool = True, catch_errors: tuple[type[Exception], ...] = (), extra_kwargs: dict[str, Any] | None = None,
) -> PhaseResult:
    """Resolve profile, invoke ``phase_fn``, render its result, and exit nonzero on failure."""
    target = resolve_profile_arg(profile, config_dir, json_output=json_output) if require_profile else None
    loaded = load_or_exit(target, json_output=json_output) if target is not None else None
    kwargs: dict[str, Any] = {"dry_run": dry_run, "runner": runner_from(ctx), **(extra_kwargs or {})}
    if pass_profile_path and target is not None:
        kwargs["profile_path"] = target
    try:
        result = phase_fn(loaded, **kwargs)
    except catch_errors as exc:  # type: ignore[misc]
        fail(str(exc), json_output=json_output, code=1)
    echo_result(result, json_output=json_output, dry_run=dry_run)
    exit_for(result)
    return result


def register_phase_command(
    app: typer.Typer, name: str, phase_fn: Any, *, help_text: str, pass_profile_path: bool = False,
    hidden: bool = False, catch_errors: tuple[type[Exception], ...] = (), extra_kwargs: dict[str, Any] | None = None,
) -> None:
    """Register a standard `--profile`/`--config`/`--dry-run`/`--json` CLI command for a phase callable or phase name."""
    def callback(
        ctx: typer.Context, profile: OptionalProfilePath = None, config_dir: ConfigDirOption = None,
        dry_run: DryRunFlag = False, json_output: JsonFlag = False,
    ) -> None:
        if isinstance(phase_fn, str):
            run_named_phase(ctx, resolve_profile_arg(profile, config_dir, json_output=json_output),
                            phase_fn, dry_run=dry_run, json_output=json_output)
            return
        invoke_phase_command(
            ctx, profile, config_dir, phase_fn, dry_run=dry_run, json_output=json_output,
            pass_profile_path=pass_profile_path, catch_errors=catch_errors, extra_kwargs=extra_kwargs,
        )

    callback.__doc__ = help_text
    app.command(name, hidden=hidden)(callback)
