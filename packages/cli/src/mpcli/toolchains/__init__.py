"""User toolchains under ~/.local: managed CPython (uv), Node LTS (fnm), and Rust (rustup)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any

import typer

from mpcli.cli_support import ConfigDirOption, DryRunFlag, JsonFlag, OptionalProfilePath, resolve_profile_arg, run_named_phase
from mpcli.machine import MachineContext


class ToolchainError(RuntimeError):
    """A toolchain step failed; the message names the step and the cause."""


def replace_symlink(target: Path, link: Path) -> bool:
    """Point link at target atomically (`ln -sfh`); return False when it already does."""
    if link.is_symlink() and os.readlink(link) == str(target):
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    staging = link.with_name(f".{link.name}.{os.getpid()}.tmp")
    staging.unlink(missing_ok=True)
    os.symlink(target, staging)
    os.replace(staging, link)
    return True


def find_tool(ctx: MachineContext, name: str, *extra: Path) -> str | None:
    """Locate an executable on PATH, in ~/.local/bin, at the Homebrew prefix, or in extra dirs."""
    from mpcli.brew import brew_prefix, find_brew

    directories = [os.environ.get("PATH", ""), str(ctx.local_bin), *map(str, extra)]
    if find_brew() is not None:
        directories.append(str(brew_prefix(ctx.runner) / "bin"))
    return shutil.which(name, path=os.pathsep.join(directories))


def ensure_formula(profile: Any, ctx: MachineContext, formula: str, executable: str, *extra: Path) -> str:
    """Return the executable, installing (and recording) its Homebrew formula when missing."""
    from mpcli import brew

    found = find_tool(ctx, executable, *extra)
    if found is not None:
        return found
    if ctx.dry_run:
        raise ToolchainError(f"{executable} is not installed; `mactrl install {formula}` would install it.")
    code = brew.register(profile, "install", [formula], runner=ctx.runner)
    found = find_tool(ctx, executable, *extra)
    if code != 0 or found is None:
        raise ToolchainError(f"Installing {formula} with Homebrew failed (exit {code}).")
    return found


def register_commands(app: typer.Typer) -> None:
    """Register legacy flat toolchain aliases (`sync-python`, `sync-node`, `sync-rust`; hidden from top-level help)."""
    for command, phase, doc in (
        ("sync-python", "python", "Roll the managed CPython and exact-sync its packages."),
        ("sync-node", "node", "Roll Node to the latest LTS and sync npm globals."),
        ("sync-rust", "rust", "Update the Rust stable toolchain and sync cargo crates."),
    ):
        def make(phase: str):
            def callback(
                ctx: typer.Context,
                profile: OptionalProfilePath = None,
                config_dir: ConfigDirOption = None,
                dry_run: DryRunFlag = False,
                json_output: JsonFlag = False,
            ) -> None:
                target = resolve_profile_arg(profile, config_dir, json_output=json_output)
                run_named_phase(ctx, target, phase, dry_run=dry_run, json_output=json_output)
            callback.__doc__ = doc
            return callback
        app.command(command, hidden=True)(make(phase))
