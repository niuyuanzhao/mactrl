"""Pake web-app builds in ~/Applications, rebuilt only when their signature changes."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shlex
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from mpcore.fs import remove_path_safe, write_file_locked
from mpcore.process import ProcessResult

from .app_installer import InstallError, bundle_id, find_app, mounted_dmg, swap_in

MANAGED_BY = "pake-sync"
PAKE_BUNDLE_PREFIX = "com.pake."
_BUILD_OUTPUT_DEPTH = 3
_ICON_SUFFIX = {"data:image/png": ".png", "data:image/jpeg": ".jpg", "data:image/jpg": ".jpg"}
StreamRunner = Callable[..., ProcessResult]


@dataclass(frozen=True)
class PakeApp:
    name: str
    url: str
    icon: str = ""
    flags: str = ""


class PakeRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    managed_by: str
    sig: str
    name: str
    url: str


@dataclass(frozen=True)
class PakeOutcome:
    name: str
    status: Literal["current", "built", "failed"]
    detail: str = ""


def signature(app: PakeApp, rustc_version: str, pake_version: str) -> str:
    """SHA-256 over the declaration fields plus toolchain versions (a toolchain bump rebuilds)."""
    payload = "\n".join([app.name, app.url, app.icon, app.flags, rustc_version, pake_version]) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _record_path(state_dir: Path, name: str) -> Path:
    return state_dir / f"{name}.json"


def read_record(state_dir: Path, name: str) -> PakeRecord | None:
    """The managed-build record for an app, or None."""
    try:
        return PakeRecord.model_validate_json(_record_path(state_dir, name).read_bytes())
    except (OSError, ValidationError):
        return None


def managed_apps(apps_dir: Path, state_dir: Path) -> set[str]:
    """Names whose `<apps_dir>/<name>.app` exists and carries a pake-sync record."""
    names = set()
    if not apps_dir.is_dir():
        return names
    for app in apps_dir.glob("*.app"):
        record = read_record(state_dir, app.stem)
        if app.is_dir() and record is not None and record.managed_by == MANAGED_BY:
            names.add(app.stem)
    return names


def unmanaged_pake_apps(roots: Iterable[Path], apps_dir: Path, state_dir: Path) -> list[str]:
    """Bundles with a `com.pake.*` identifier that lack a record or live outside apps_dir."""
    managed = managed_apps(apps_dir, state_dir)
    found = []
    for root in roots:
        if not root.is_dir():
            continue
        for app in sorted(root.glob("*.app")):
            if not app.is_dir() or (root == apps_dir and app.stem in managed):
                continue
            if bundle_id(app).startswith(PAKE_BUNDLE_PREFIX):
                found.append(str(app))
    return sorted(found)


def materialize_icon(icon: str, work: Path) -> tuple[str | None, str | None]:
    """Turn a data: URI into a local file (pake accepts paths or URLs); return (arg, warning)."""
    if not icon.startswith("data:"):
        return (icon or None), None
    head, _, payload = icon.partition(",")
    suffix = next((value for key, value in _ICON_SUFFIX.items() if head.startswith(key)), None)
    if suffix is None:
        return None, "unsupported data: icon type; --icon skipped"
    try:
        data = base64.b64decode(payload, validate=False)
    except (binascii.Error, ValueError):
        return None, "invalid base64 icon; --icon skipped"
    path = work / f"icon{suffix}"
    write_file_locked(path, data)
    return str(path), None


def _build_artifacts(work: Path) -> list[Path]:
    """Find bundle and image outputs without traversing symlinks or descending into bundles."""
    artifacts: list[Path] = []
    level = [work]
    for _ in range(_BUILD_OUTPUT_DEPTH):
        following: list[Path] = []
        for directory in level:
            if directory.is_symlink():
                raise OSError(f"Refusing symlinked Pake work directory: {directory}")
            for child in sorted(directory.iterdir()):
                if child.suffix in {".app", ".dmg"}:
                    artifacts.append(child)
                elif not child.is_symlink() and child.is_dir():
                    following.append(child)
        level = following
    return artifacts


class PakeBuilder:
    """Build declared apps with the pake CLI and install them under apps_dir."""

    def __init__(self, *, apps_dir: Path, state_dir: Path, work_root: Path, pake: str,
                 runner: StreamRunner, env: Mapping[str, str] | None = None) -> None:
        self.apps_dir = apps_dir
        self.state_dir = state_dir
        self.work_root = work_root
        self._pake = pake
        self._runner = runner
        self._env = dict(env or {})

    def needs_build(self, app: PakeApp, sig: str) -> bool:
        """True unless the app exists and its record carries the same signature."""
        record = read_record(self.state_dir, app.name)
        return not ((self.apps_dir / f"{app.name}.app").is_dir() and record is not None and record.sig == sig)

    def build(self, app: PakeApp, sig: str) -> PakeOutcome:
        """Build and install an app, retaining staging outputs only until success or its next rebuild."""
        if not app.name or Path(app.name).name != app.name or app.name in {".", ".."}:
            raise OSError(f"Invalid Pake app name: {app.name!r}")
        work = self.work_root / app.name
        for directory in (self.work_root, work):
            if directory.is_symlink():
                raise OSError(f"Refusing symlinked Pake work directory: {directory}")
        work.mkdir(parents=True, exist_ok=True)
        for leftover in _build_artifacts(work):
            remove_path_safe(leftover)
        icon_arg, warning = materialize_icon(app.icon, work)
        # `--targets app` avoids the DMG step, whose Finder scripting hangs without a GUI session;
        # user flags come last so an explicit --targets wins.
        argv = [self._pake, app.url, "--name", app.name, "--targets", "app"]
        argv += ["--icon", icon_arg] if icon_arg else []
        argv += shlex.split(app.flags)
        result = self._runner(argv, cwd=work, env=self._env, capture=False)
        if result.timed_out or result.returncode != 0:
            return PakeOutcome(app.name, "failed", "pake build failed")
        built = find_app(work, "*.app", max_depth=_BUILD_OUTPUT_DEPTH) or self._app_from_dmg(work)
        if built is None:
            return PakeOutcome(app.name, "failed", "no .app produced")
        target = self.apps_dir / f"{app.name}.app"
        # Drop the record before replacing so a half-finished swap never looks current.
        _record_path(self.state_dir, app.name).unlink(missing_ok=True)
        try:
            swap_in(built, target, runner=lambda cmd: self._runner(list(cmd), capture=True))
        except InstallError:
            return PakeOutcome(app.name, "failed", f"could not copy the app into {self.apps_dir}")
        record = PakeRecord(managed_by=MANAGED_BY, sig=sig, name=app.name, url=app.url)
        write_file_locked(_record_path(self.state_dir, app.name), record.model_dump_json().encode("utf-8"))
        warnings = [warning] if warning else []
        try:
            for artifact in _build_artifacts(work):
                remove_path_safe(artifact)
        except OSError as exc:
            warnings.append(f"could not clean Pake build artifacts in {work}: {exc}")
        return PakeOutcome(app.name, "built", "; ".join(warnings))

    def _app_from_dmg(self, work: Path) -> Path | None:
        """Older pake versions only emit a DMG: copy the bundle out of it (legacy fallback)."""
        dmg = next((path for path in _build_artifacts(work)
                    if path.suffix == ".dmg" and not path.is_symlink() and path.is_file()), None)
        if dmg is None:
            return None
        try:
            with mounted_dmg(dmg, lambda cmd: self._runner(list(cmd), capture=True), quiet=True) as mount:
                inner = find_app(mount, "*.app", max_depth=2)
                if inner is None:
                    return None
                destination = work / inner.name
                remove_path_safe(destination)
                copied = self._runner(["/usr/bin/ditto", str(inner), str(destination)], capture=True)
                return destination if not copied.timed_out and copied.returncode == 0 else None
        except InstallError:
            return None

    def stale(self, declared: Sequence[str]) -> list[str]:
        """Managed apps that are no longer declared (reported, never deleted automatically)."""
        return sorted(managed_apps(self.apps_dir, self.state_dir) - set(declared))


def tool_version(runner: StreamRunner, argv: Sequence[str], env: Mapping[str, str] | None = None) -> str:
    """First line of a `--version` call, or `unknown`."""
    try:
        result = runner(list(argv), env=dict(env or {}), capture=True, timeout=60)
    except OSError:
        return "unknown"
    text = result.stdout.decode("utf-8", errors="replace").strip()
    return text.splitlines()[0] if result.returncode == 0 and text else "unknown"


def pake_env(local_bin: Path, npm_prefix: Path, rust_root: Path) -> dict[str, str]:
    """PATH and Rust homes pake needs to compile Tauri apps."""
    path = os.pathsep.join([str(local_bin), str(npm_prefix / "bin"), str(rust_root / "cargo" / "bin"),
                            os.environ.get("PATH", "")])
    return {"PATH": path, "CARGO_HOME": str(rust_root / "cargo"), "RUSTUP_HOME": str(rust_root / "rustup")}
