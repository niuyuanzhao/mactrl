"""One-time cutover import of legacy machine state into `<state_dir>/machine` (never deletes)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from mpcore.fs import write_file_locked
from mpcli.cli_support import DryRunFlag, JsonFlag, ProfilePath, echo_result, exit_for, load_or_exit, runner_from
from mpcli.installers.apps import import_legacy_state
from mpcli.machine import MachineContext, machine_context, read_text_list
from mpcli.phases import PhaseResult
from mpcli.toolchains.python import CONSOLE_MANIFEST

LEGACY_STATE_PARTS = (".local", "share", "macosconfigs")


def import_console_scripts(legacy_root: Path, ctx: MachineContext, *, dry_run: bool) -> list[str]:
    """Union the legacy console-script manifest into the current one so those links stay managed."""
    legacy = read_text_list(legacy_root / CONSOLE_MANIFEST, required=False)
    target = ctx.state_dir / CONSOLE_MANIFEST
    current = read_text_list(target, required=False)
    added = [name for name in legacy if name not in current]
    if added and not dry_run:
        merged = current + added
        write_file_locked(target, ("\n".join(merged) + "\n").encode("utf-8"))
    return [f"console-script manifest: add {', '.join(added)}"] if added else []


def migrate_legacy_state(profile: Any, *, dry_run: bool, runner: Any = None,
                         legacy_root: Path | None = None) -> PhaseResult:
    """Import legacy console-script, Pake, GitHub, and SourceForge state; existing state wins."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    root = legacy_root or ctx.home.joinpath(*LEGACY_STATE_PARTS)
    if not root.is_dir():
        return PhaseResult(name="migrate-legacy-state", status="ok", message=f"No legacy state at {root}.")
    actions = import_console_scripts(root, ctx, dry_run=dry_run)
    actions += import_legacy_state(profile, root, dry_run=dry_run)
    return PhaseResult(name="migrate-legacy-state", status="changed" if actions else "ok",
                       actions=tuple(actions),
                       message=f"Legacy files under {root} were left in place.")


_Root = Annotated[Path | None, typer.Option("--legacy-root", help="Legacy state dir (default ~/.local/share/macosconfigs).")]


def register_commands(app: typer.Typer) -> None:
    """Add `migrate-legacy-state`."""

    @app.command("migrate-legacy-state")
    def _migrate(ctx: typer.Context, profile: ProfilePath, legacy_root: _Root = None, dry_run: DryRunFlag = False,
                 json_output: JsonFlag = False) -> None:
        """Import legacy receipts, Pake signatures, and the console-script manifest (idempotent, non-destructive)."""
        loaded = load_or_exit(profile, json_output=json_output)
        result = migrate_legacy_state(loaded, dry_run=dry_run, runner=runner_from(ctx), legacy_root=legacy_root)
        echo_result(result, json_output=json_output, dry_run=dry_run)
        exit_for(result)
