"""Hammerspoon Terminal hotkeys: packaged init.lua staged at a stable non-Cellar path."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import typer

from mpcore.fs import write_file_locked
from mpcli.cli_support import DryRunFlag, JsonFlag, ProfilePath, echo_result, exit_for, load_or_exit, runner_from
from mpcli.machine import machine_context
from mpcli.phases import PhaseResult

PACKAGED_INIT = Path(__file__).resolve().parent / "init.lua"
APP_PATH = Path("/Applications/Hammerspoon.app")
_BEGIN_MARKER = "-- >>> mactrl hammerspoon >>>"
_END_MARKER = "-- <<< mactrl hammerspoon <<<"
_LEGACY_HEADER = "-- Managed by macos-platform: loads the packaged Terminal hotkeys."
_LEGACY_LOADER_RE = re.compile(
    r"(?m)^--[ \t]*MacOSConfigs Loader[ \t]*\n(?:(?!^--[ \t]*>>>).)*?^end[ \t]*\n?",
    re.DOTALL,
)


def _lua_string(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    return f'"{escaped}"'


def render_loader(init_path: Path = PACKAGED_INIT) -> str:
    """Fenced stub for ~/.hammerspoon/init.lua loading the stable staged configuration."""
    target = _lua_string(str(init_path))
    configdir = _lua_string(str(init_path.parent))
    return (
        f"{_BEGIN_MARKER}\n"
        "-- Managed by mactrl: loads the packaged Terminal hotkeys.\n"
        f"local platform_init = {target}\n"
        "if hs.fs.attributes(platform_init) then\n"
        f"    hs.configdir = {configdir}\n"
        "    dofile(platform_init)\n"
        '    hs.alert.show("Hammerspoon platform configuration loaded", 2)\n'
        "end\n"
        f"{_END_MARKER}\n"
    )


def _merge_lua_loader(existing: str, block: str) -> str:
    if not existing.strip() or existing.lstrip().startswith(_LEGACY_HEADER):
        return block
    pattern = re.compile(
        rf"(?m)^{re.escape(_BEGIN_MARKER)}\n.*?^{re.escape(_END_MARKER)}[ \t]*\n?",
        re.DOTALL,
    )
    if pattern.search(existing):
        replaced = pattern.sub(lambda _: block, existing, count=1)
        replaced = _LEGACY_LOADER_RE.sub("", replaced)
        return replaced if replaced.endswith("\n") else replaced + "\n"
    if _LEGACY_LOADER_RE.search(existing):
        replaced = _LEGACY_LOADER_RE.sub(lambda _: block, existing, count=1)
        replaced = _LEGACY_LOADER_RE.sub("", replaced)
        return replaced if replaced.endswith("\n") else replaced + "\n"
    sep = "\n" if existing.endswith("\n") else "\n\n"
    return f"{existing}{sep}{block}"


def loader_path(home: Path) -> Path:
    """Location of the user's Hammerspoon entry file."""
    return home / ".hammerspoon" / "init.lua"


def staged_init_path(state_dir: Path) -> Path:
    """Stable non-Cellar copy of packaged init.lua (survives `brew upgrade mactrl`)."""
    return state_dir / "hammerspoon" / "init.lua"


def stage_packaged_init(state_dir: Path, source: Path = PACKAGED_INIT, *, dry_run: bool = False) -> tuple[Path, bool]:
    """Copy packaged init.lua into `<state_dir>/hammerspoon/init.lua` when missing or changed."""
    target = staged_init_path(state_dir)
    payload = source.read_bytes()
    if target.is_file() and not target.is_symlink() and target.read_bytes() == payload:
        return target, False
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, payload, file_mode=0o644)
    return target, True


def install_loader(home: Path, init_path: Path = PACKAGED_INIT, *, dry_run: bool = False) -> bool:
    """Write or update the fenced loader block in ~/.hammerspoon/init.lua; True when changed."""
    target = loader_path(home)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    rendered = _merge_lua_loader(existing, render_loader(init_path))
    if existing == rendered and target.is_file():
        return False
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(target, rendered.encode("utf-8"), file_mode=0o644)
    return True


@dataclass(frozen=True)
class HammerspoonCheck:
    """Read-only state: the app is installed and the loader stub is current."""

    app_installed: bool
    loader_current: bool


def check(home: Path, init_path: Path = PACKAGED_INIT, *, app_path: Path = APP_PATH) -> HammerspoonCheck:
    """Report whether Hammerspoon is installed and the loader contains the current managed block."""
    target = loader_path(home)
    current = target.is_file() and render_loader(init_path).strip() in target.read_text(encoding="utf-8")
    return HammerspoonCheck(app_path.is_dir(), current)


def run_hammerspoon_phase(profile: Any, *, dry_run: bool, runner: Any = None) -> PhaseResult:
    """Stage packaged init.lua at a stable path and update ~/.hammerspoon/init.lua."""
    ctx = machine_context(profile, runner=runner, dry_run=dry_run)
    staged, staged_changed = stage_packaged_init(ctx.state_dir, PACKAGED_INIT, dry_run=dry_run)
    loader_changed = install_loader(ctx.home, staged, dry_run=dry_run)
    state = check(ctx.home, staged)
    warnings = () if state.app_installed else ("Hammerspoon.app is not installed (cask hammerspoon).",)
    actions: list[str] = []
    if staged_changed:
        actions.append(f"stage {staged}")
    if loader_changed:
        actions.append(f"write {loader_path(ctx.home)}")
    return PhaseResult(
        name="hammerspoon",
        status="changed" if actions else "ok",
        warnings=warnings,
        actions=tuple(actions),
    )


def register_commands(app: typer.Typer) -> None:
    """Add the `hammerspoon` command."""

    @app.command("hammerspoon")
    def _hammerspoon(ctx: typer.Context, profile: ProfilePath, dry_run: DryRunFlag = False,
                     json_output: JsonFlag = False) -> None:
        """Install the Hammerspoon loader stub."""
        loaded = load_or_exit(profile, json_output=json_output)
        result = run_hammerspoon_phase(loaded, dry_run=dry_run, runner=runner_from(ctx))
        echo_result(result, json_output=json_output, dry_run=dry_run)
        exit_for(result)
