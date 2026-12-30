"""Pake web-app builds in ~/Applications, rebuilt only when their signature changes."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from mpcore.fs import file_lock, remove_path_safe, write_file_locked
from mpcore.process import ProcessResult

from .app_installer import InstallError, bundle_id, find_app, mounted_dmg, swap_in

MANAGED_BY = "pake-sync"
PAKE_BUNDLE_PREFIX = "com.pake."
_BUILD_OUTPUT_DEPTH = 3
_ICON_SUFFIX = {"data:image/png": ".png", "data:image/jpeg": ".jpg", "data:image/jpg": ".jpg"}
_CRATE = re.compile(r"[A-Za-z0-9_-]+")
_UNIT_HASH = re.compile(r"[0-9a-f]{16}")
_FLAT_UNIT = re.compile(r"([A-Za-z0-9_-]+)-([0-9a-f]{16})")
_DEP_OUTPUT = re.compile(r"(?:lib)?([A-Za-z0-9_-]+)-([0-9a-f]{16})(?:\.(?:d|a|rmeta|rlib|dylib|so))?")
_PAKE_BINARY = re.compile(r"pake-[a-z0-9_-]+")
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


def _directories(root: Path) -> Iterator[Path]:
    if root.is_symlink() or not root.is_dir():
        return
    yield from (path for path in sorted(root.iterdir()) if not path.is_symlink() and path.is_dir())


def _target_profiles(pake: str, npm_prefix: Path) -> list[Path]:
    package = npm_prefix.resolve() / "lib/node_modules/pake-cli"
    # Never clean up after a PATH-shadowing or externally linked package install.
    if package.resolve() != package or not Path(pake).resolve().is_relative_to(package):
        return []
    target = package / "src-tauri/target"
    if target.resolve() != target or not target.is_dir():
        return []
    return [profile for root in (target, *_directories(target)) for profile in _directories(root)
            if profile.name in {"debug", "release"}]


def _fingerprint_dirs(profile: Path) -> Iterator[tuple[str, str, Path, Path]]:
    # Cargo's flat target layout and its newer per-crate build directory layout.
    for unit in _directories(profile / ".fingerprint"):
        if match := _FLAT_UNIT.fullmatch(unit.name):
            yield match[1], match[2], unit, unit
    for crate in _directories(profile / "build"):
        if _CRATE.fullmatch(crate.name):
            for unit in _directories(crate):
                fingerprints = unit / "fingerprint"
                if _UNIT_HASH.fullmatch(unit.name) and not fingerprints.is_symlink() and fingerprints.is_dir():
                    yield crate.name, unit.name, unit, fingerprints


def _compiler_id(files: Sequence[Path]) -> int | None:
    compilers: set[int] = set()
    for path in files:
        try:
            if path.is_symlink() or not path.is_file():
                return None
            data = json.loads(path.read_bytes())
            rustc = data.get("rustc") if isinstance(data, dict) else None
            if type(rustc) is not int:
                return None
            compilers.add(rustc)
        except (FileNotFoundError, ValueError):
            return None
    return next(iter(compilers)) if len(compilers) == 1 else None


def _obsolete_cargo_units(profiles: Sequence[Path], started_ns: int) -> Iterator[Path]:
    units = {profile: list(_fingerprint_dirs(profile)) for profile in profiles}
    current: dict[Path, set[int]] = {}
    for profile, entries in units.items():
        for crate, _, _, fingerprints in entries:
            if crate != "pake":
                continue
            binary = fingerprints / "bin-pake.json"
            if not binary.is_symlink() and binary.is_file() and binary.stat().st_mtime_ns >= started_ns:
                compiler = _compiler_id([binary])
                if compiler is not None:
                    current.setdefault(profile, set()).add(compiler)
    all_current = set().union(*current.values())
    if len(all_current) != 1:
        return  # No freshly compiled Pake binary, or conflicting compiler evidence.
    active_compiler = next(iter(all_current))
    active_profiles = set(current) | {profile.parent.parent / profile.name for profile in current}
    for profile in sorted(active_profiles.intersection(units)):
        # Retain multiple hashes from the same compiler: one build can legitimately use several.
        stale: set[tuple[str, str]] = set()
        keep: set[tuple[str, str]] = set()
        for crate, digest, unit, fingerprints in units[profile]:
            files = list(fingerprints.glob("*.json"))
            compiler = _compiler_id(files)
            key = (crate.replace("-", "_"), digest)
            if (compiler is not None and compiler != active_compiler
                    and all(path.stat().st_mtime_ns < started_ns for path in files)):
                yield unit
                if unit == fingerprints:  # flat layouts put outputs in sibling directories
                    stale.add(key)
            else:
                keep.add(key)
        for directory in (profile / "build", profile / "deps"):
            if directory.is_symlink() or not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.is_symlink() or entry.stat().st_mtime_ns >= started_ns:
                    continue
                match = (_FLAT_UNIT if directory.name == "build" else _DEP_OUTPUT).fullmatch(entry.name)
                if match and (match[1].replace("-", "_"), match[2]) in stale - keep:
                    yield entry


def _binary_key(name: str) -> str:
    # Protect all plausible punctuation/case spellings of a declared app.
    return re.sub(r"[ ._-]+", "", name.lower())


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

    @property
    def _work_lock(self) -> Path:
        return self.work_root.with_name(f".{self.work_root.name}.lock")

    def build(self, app: PakeApp, sig: str) -> PakeOutcome:
        """Build and install an app, retaining staging outputs only until success or its next rebuild."""
        with file_lock(self._work_lock):
            return self._build(app, sig)

    def _build(self, app: PakeApp, sig: str) -> PakeOutcome:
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

    def prune_stale_cache(self, declared: Sequence[PakeApp], npm_prefix: Path, *, dry_run: bool,
                          built_since_ns: int | None = None) -> tuple[list[str], list[str]]:
        """Plan or remove obsolete managed staging, Pake binaries, and proven old Cargo units."""
        actions: list[str] = []
        warnings: list[str] = []

        def prune(path: Path) -> None:
            try:
                if dry_run or remove_path_safe(path):
                    actions.append(f"{'prune' if dry_run else 'pruned'} stale Pake cache {path}")
            except OSError as exc:
                warnings.append(f"could not clean Pake cache in {path}: {exc}")

        names = {app.name for app in declared}
        try:
            with ExitStack() as locks:
                if not dry_run and self.work_root.is_dir() and not self.work_root.is_symlink():
                    locks.enter_context(file_lock(self._work_lock, blocking=False))
                stale_work = [work for work in _directories(self.work_root) if work.name not in names]
                retired_binaries = {_binary_key(work.name) for work in stale_work}
                records = self.state_dir.glob("*.json") if not self.state_dir.is_symlink() else ()
                for record_path in records:
                    name = record_path.stem
                    if name not in names and not record_path.is_symlink() and record_path.is_file():
                        record = read_record(self.state_dir, name)
                        if record is not None and record.managed_by == MANAGED_BY and record.name == name:
                            retired_binaries.add(_binary_key(name))
                profiles = _target_profiles(self._pake, npm_prefix)
                if not dry_run:
                    for profile in sorted(profiles):
                        for lock in (".cargo-build-lock", ".cargo-artifact-lock"):
                            locks.enter_context(file_lock(profile / lock, blocking=False))
                binaries = {_binary_key(name) for name in names}
                for app in declared:
                    flags = iter(shlex.split(app.flags))
                    for flag in flags:
                        if flag in {"--name", "-n"}:
                            binaries.add(_binary_key(next(flags, "")))
                        elif flag.startswith("--name="):
                            binaries.add(_binary_key(flag.removeprefix("--name=")))
                # Keep staging ownership evidence if a binary could not be removed.
                binary_warnings = len(warnings)
                retired_binaries -= binaries
                for profile in profiles:
                    for path in sorted(profile.iterdir()):
                        if (_PAKE_BINARY.fullmatch(path.name) and _binary_key(path.name[5:]) in retired_binaries
                                and not path.is_symlink() and path.is_file() and os.access(path, os.X_OK)):
                            prune(path)
                if len(warnings) == binary_warnings:
                    for work in stale_work:
                        prune(work)
                if built_since_ns is not None:
                    # Collect before deleting: partial observations must not authorize a prune.
                    for path in list(_obsolete_cargo_units(profiles, built_since_ns)):
                        prune(path)
        except (OSError, RuntimeError, ValueError) as exc:
            warnings.append(f"could not clean Pake cache: {exc}")
        return actions, warnings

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
