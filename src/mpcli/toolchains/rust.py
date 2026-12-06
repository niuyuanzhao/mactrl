"""Rust stable via the Homebrew rustup under ~/.local/share/rust, plus declared cargo crates."""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from mpcli.machine import MachineContext, machine_context
from mpcli.manifest import active_packages
from mpcli.phases import PhaseResult
from mpcli.runner import Runner, describe_failure, succeeded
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
    cargo = ctx.local_bin / "cargo"
    root = ctx.rust_root / "cargo"
    if not os.access(cargo, os.X_OK) or not root.is_dir():
        return set()
    result = ctx.runner([str(cargo), "install", "--root", str(root), "--list"], env=_env(ctx), capture=True, timeout=120)
    return parse_cargo_list(result.stdout.decode("utf-8", errors="replace")) if succeeded(result) else set()


def _run(ctx: MachineContext, argv: list[str], *, capture: bool = True) -> None:
    result = ctx.runner(argv, env=_env(ctx), capture=capture, timeout=1800 if capture else None)
    if not succeeded(result):
        raise ToolchainError(describe_failure(result))


def run_phase(profile: Any, *, dry_run: bool, runner: Runner | None = None) -> PhaseResult:
    """Ensure stable is the default, update it, link the rustup shims, then sync crates."""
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
    except (ToolchainError, OSError) as exc:
        return PhaseResult(name="rust", status="failed", message=str(exc), actions=tuple(actions),
                           warnings=tuple(warnings), exit_code=1)
    return PhaseResult(name="rust", status="changed", actions=tuple(actions), warnings=tuple(warnings),
                       message=f"CARGO_HOME={ctx.rust_root / 'cargo'}")


def cargo_inventory(profile: Any, ctx: MachineContext) -> tuple[set[str], set[str]]:
    """Declared crates and crates installed under the managed root (read-only)."""
    return set(active_packages(profile, "cargo")), installed_crates(ctx)
