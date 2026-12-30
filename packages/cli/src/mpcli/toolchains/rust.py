"""Rust stable via the Homebrew rustup under ~/.local/share/rust, plus declared cargo crates."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from mpcore.fs import file_lock, remove_path_safe
from mpcli.machine import MachineContext, machine_context, offline_requested
from mpcli.manifest import active_packages, inspect_managed_packages
from mpcli.phases import PhaseResult
from mpcli.runner import Runner, checked_run, describe_failure, succeeded
from mpcli.toolchains import ToolchainError, ensure_formula, find_tool, replace_symlink

SHIMS = ("cargo", "rustc", "rustup", "rustdoc")
_CRATE = re.compile(r"([A-Za-z0-9_-]+) v\S+")


def _env(ctx: MachineContext) -> dict[str, str]:
    cargo_home = ctx.rust_root / "cargo"
    path = os.pathsep.join([str(ctx.local_bin), str(cargo_home / "bin"), os.environ.get("PATH", "")])
    return {"CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(ctx.rust_root / "rustup"), "PATH": path}


def parse_cargo_list(text: str) -> set[str]:
    """Crate names from `cargo install --list` (header lines only)."""
    return {match[1] for line in text.splitlines() if (match := _CRATE.match(line))}


def _rustup_bin_dir(ctx: MachineContext) -> Path | None:
    from mpcli.brew import brew_prefix, find_brew

    if find_brew() is None:
        return None
    directory = brew_prefix(ctx.runner) / "opt" / "rustup" / "bin"
    return directory if directory.is_dir() else None


def installed_crates(ctx: MachineContext) -> set[str]:
    """Crates installed under the managed CARGO_HOME root."""
    return inspect_managed_packages(
        "cargo",
        ctx.rust_root / "cargo",
        binary=ctx.local_bin / "cargo",
        runner=lambda argv: ctx.runner(list(argv), env=_env(ctx), capture=True, timeout=120),
        strict=False,
    )


def _run(ctx: MachineContext, argv: list[str], *, capture: bool = True) -> None:
    checked_run(
        ctx.runner, argv, env=_env(ctx), capture=capture, timeout=1800 if capture else None, error_cls=ToolchainError
    )


def _clean_cargo_cache(ctx: MachineContext, actions: list[str], warnings: list[str]) -> None:
    cargo_home = ctx.rust_root / "cargo"
    try:
        if cargo_home.resolve() != ctx.home.resolve() / cargo_home.relative_to(ctx.home):
            warnings.append(f"could not clean Cargo cache: unsafe CARGO_HOME {cargo_home}")
            return
        caches: list[Path] = []
        for group, names in (("registry", ("cache", "src")), ("git", ("checkouts", "db"))):
            root = cargo_home / group
            if root.is_symlink():
                warnings.append(f"could not clean Cargo cache: symlinked directory {root}")
                continue
            caches.extend(entry for name in names if not (entry := root / name).is_symlink() and entry.is_dir())
        if not caches:
            return
        # Respect both Cargo's download and mutation locks: cache source files can be in use by a build.
        with (file_lock(cargo_home / ".package-cache", blocking=False),
              file_lock(cargo_home / ".package-cache-mutate", blocking=False)):
            for entry in caches:
                try:
                    if not entry.parent.is_symlink() and not entry.is_symlink() and remove_path_safe(entry):
                        actions.append(f"cleaned Cargo cache {entry.relative_to(cargo_home)}")
                except OSError as exc:
                    warnings.append(f"could not clean Cargo cache in {entry}: {exc}")
    except (OSError, RuntimeError, ValueError) as exc:
        warnings.append(f"could not clean Cargo cache in {cargo_home}: {exc}")


def run_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None,
              offline: bool | None = None) -> PhaseResult:
    """Sync stable Rust and declared crates, then discard managed Cargo download caches when online."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    actions: list[str] = []
    warnings: list[str] = []
    try:
        rustup_dir = _rustup_bin_dir(ctx)
        rustup = ensure_formula(profile, ctx, "rustup", "rustup", *([rustup_dir] if rustup_dir else []))
        rustup_dir = rustup_dir or _rustup_bin_dir(ctx)
        actions += ["rustup default stable", "rustup update stable"]
        if not dry_run:
            for directory in (ctx.local_bin, ctx.rust_root / "cargo", ctx.rust_root / "rustup"):
                directory.mkdir(parents=True, exist_ok=True)
            default = ctx.runner([rustup, "default", "stable"], env=_env(ctx), capture=True, timeout=1800)
            if not succeeded(default):
                _run(ctx, [rustup, "install", "stable"])
            _run(ctx, [rustup, "update", "stable"])
            if rustup_dir is not None:
                for name in SHIMS:
                    if os.access(rustup_dir / name, os.X_OK) and replace_symlink(rustup_dir / name, ctx.local_bin / name):
                        actions.append(f"link {name} -> {rustup_dir / name}")
        declared = set(active_packages(profile, "cargo"))
        installed = installed_crates(ctx)
        cargo = find_tool(ctx, "cargo") or str(ctx.local_bin / "cargo")
        root = str(ctx.rust_root / "cargo")
        for crate in sorted(declared - installed):
            actions.append(f"cargo install {crate}")
            if not dry_run:
                _run(ctx, [cargo, "install", "--root", root, crate], capture=False)
        for crate in sorted(installed - declared):
            actions.append(f"cargo uninstall {crate}")
            if not dry_run:
                result = ctx.runner([cargo, "uninstall", "--root", root, crate], env=_env(ctx), capture=True, timeout=600)
                if not succeeded(result):
                    warnings.append(f"cargo uninstall {crate} failed: {describe_failure(result)}")
        if not dry_run and not warnings and not offline_requested(profile, offline):
            _clean_cargo_cache(ctx, actions, warnings)
    except (ToolchainError, OSError) as exc:
        return PhaseResult(name="rust", status="failed", message=str(exc), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=1)
    return PhaseResult(name="rust", status="changed", actions=tuple(actions), warnings=tuple(warnings),
                       message=f"CARGO_HOME={ctx.rust_root / 'cargo'}")


def cargo_inventory(profile: Any, ctx: MachineContext, *, resolved: Any | None = None) -> tuple[set[str], set[str]]:
    """Declared crates and crates installed under the managed root (read-only)."""
    return set(active_packages(profile, "cargo", resolved=resolved)), installed_crates(ctx)
