"""macctl phase and commands for TeX Live font registration (`fonts` / `mactex`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer

from mpcli.cli_support import DryRunFlag, JsonFlag, ProfilePath, echo_result, exit_for, load_or_exit, runner_from
from mpcli.machine import machine_context, read_text_list
from mpcli.phases import PhaseResult
from mpcli.runner import Runner

TEXLIVE_PARENT = Path("/usr/local/texlive")
FONT_EXCLUDES_FILE = "font-excludes.txt"


def run_fonts_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
                    texlive_parent: Path = TEXLIVE_PARENT) -> PhaseResult:
    """Register the newest TeX Live fonts in place; unregister stale, excluded, and older-year fonts."""
    from .mactex import CoreTextFonts, sync_texlive_fonts

    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    try:
        excludes = read_text_list(ctx.package_file(FONT_EXCLUDES_FILE), required=False) if ctx.packages_dir else []
        result = sync_texlive_fonts(texlive_parent, CoreTextFonts(runner=ctx.runner), excludes=excludes,
                                    dry_run=dry_run)
    except (OSError, RuntimeError, ValueError) as exc:
        return PhaseResult(name="fonts", status="failed", message=str(exc), exit_code=1)
    summary = (f"{result.registered} registered (added {result.added}, dropped {result.dropped}, "
               f"excluded {result.excluded}, unreadable {len(result.unreadable)}).")
    warnings = list(result.warnings)
    if result.unreadable:
        warnings.append("CoreText cannot read: " + ", ".join(Path(path).name for path in result.unreadable))
    message = result.message if result.status == "skipped" or (result.status == "failed" and result.message) else summary
    actions = [f"register {result.added} font(s)"] if result.added else []
    actions += [f"unregister {result.dropped} font(s)"] if result.dropped else []
    return PhaseResult(name="fonts", status=result.status, message=message, warnings=tuple(warnings),
                       actions=tuple(actions), exit_code=1 if result.status == "failed" else 0)


def register_commands(app: typer.Typer) -> None:
    """Add `fonts` (alias `mactex`)."""
    for name in ("fonts", "mactex"):
        def make_fonts():
            def callback(ctx: typer.Context, profile: ProfilePath, dry_run: DryRunFlag = False,
                         json_output: JsonFlag = False) -> None:
                loaded = load_or_exit(profile, json_output=json_output)
                result = run_fonts_phase(loaded, dry_run=dry_run, runner=runner_from(ctx))
                echo_result(result, json_output=json_output, dry_run=dry_run)
                exit_for(result)
            callback.__doc__ = "Register TeX Live fonts in place through CoreText."
            return callback
        app.command(name)(make_fonts())
