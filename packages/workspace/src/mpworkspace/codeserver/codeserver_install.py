"""Native code-server: standalone release install, `current` symlink, config, settings drift, check/purge.

The upstream standalone archive bundles its own Node, so neither Homebrew nor a
system Node is involved. `version: latest` follows upstream and takes the
checksum from the same release API response (the asset digest GitHub recorded
at upload); a pinned version must carry its sha256. An archive is unpacked into
`<dist_root>/<version>`, `current` flips atomically, and one older version is
kept for rollback. The rendered config is owned by the platform; the user
settings file and the extensions directory belong to the editor, so differences
are reported and never overwritten.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import difflib
import hashlib
import ipaddress
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import tarfile
import tempfile
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from mpcore.fs import file_lock, remove_path_safe as _remove_path_safe, write_file_locked
from mpcore.paths import default_cache_dir_str, default_state_dir_str
from mpcore.reconcile import PlanAction

RELEASES_API = "https://api.github.com/repos/coder/code-server/releases/latest"
DOWNLOAD_URL = "https://github.com/coder/code-server/releases/download/v{version}/{asset}"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FetchJson = Callable[[str], Mapping[str, Any]]
Download = Callable[[str, Path], None]


def _expand(path: str, home: Path) -> Path:
    return home / path[2:] if path.startswith("~/") else Path(path)


class CodeServerSettings(BaseModel):
    """Declared code-server install and runtime settings."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str = "latest"
    sha256: str | None = None
    dist_root: str = default_state_dir_str("code-server")
    cache_dir: str = default_cache_dir_str("code-server")
    config_path: str = "~/.config/code-server/config.yaml"
    user_data_dir: str = "~/.local/share/code-server"
    settings_source: str | None = None
    auth: str = "none"
    bind_addr: str = "127.0.0.1:19100"
    extensions_dir: str = "~/.vscode/extensions"
    keep_old: int = Field(default=1, ge=0, le=5)

    @field_validator("version")
    @classmethod
    def _version(cls, value: str) -> str:
        if value != "latest" and not _VERSION_RE.fullmatch(value):
            raise ValueError("version must be 'latest' or MAJOR.MINOR.PATCH")
        return value

    @field_validator("sha256")
    @classmethod
    def _sha(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_RE.fullmatch(value):
            raise ValueError("sha256 must be 64 lowercase hex digits without a prefix")
        return value

    @model_validator(mode="after")
    def _pin_and_exposure(self) -> CodeServerSettings:
        if self.version != "latest" and self.sha256 is None:
            raise ValueError("a pinned version needs its sha256")
        if self.auth not in ("none", "password"):
            raise ValueError("auth must be 'none' or 'password'")
        host, _, port = self.bind_addr.rpartition(":")
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            raise ValueError("bind_addr must be host:port")
        if self.auth == "none" and not ipaddress.ip_address(host.strip("[]")).is_loopback:
            raise ValueError("auth: none requires a loopback bind address")
        return self

    @property
    def port(self) -> int:
        return int(self.bind_addr.rpartition(":")[2])


@dataclass(frozen=True)
class Release:
    """Resolved upstream release; sha256 None means 'keep the installed version'."""

    version: str
    sha256: str | None
    url: str | None
    note: str = ""


def asset_name(version: str, machine: str | None = None) -> str:
    """Standalone archive name for this Mac's architecture."""
    arch = {"arm64": "macos-arm64", "x86_64": "macos-amd64"}.get(machine or platform.machine())
    if arch is None:
        raise ValueError(f"unsupported architecture: {machine or platform.machine()}")
    return f"code-server-{version}-{arch}.tar.gz"


def installed_version(settings: CodeServerSettings, home: Path) -> str | None:
    """Version directory the `current` symlink points at, if it resolves."""
    current = _expand(settings.dist_root, home) / "current"
    if not current.is_symlink() or not current.is_dir():
        return None
    return Path(os.readlink(current)).name


def resolve_release(
    settings: CodeServerSettings,
    *,
    home: Path,
    fetch_json: FetchJson,
    machine: str | None = None,
) -> Release:
    """Pinned: use the pin. Latest: tag and asset digest from one API response; offline keeps the installed version."""
    if settings.version != "latest":
        asset = asset_name(settings.version, machine)
        return Release(settings.version, settings.sha256, DOWNLOAD_URL.format(version=settings.version, asset=asset))
    reason = "upstream release metadata is unreachable"
    try:
        data = fetch_json(RELEASES_API)
        tag = str(data.get("tag_name") or "").removeprefix("v")
        if _VERSION_RE.fullmatch(tag):
            asset = asset_name(tag, machine)
            for item in data.get("assets") or []:
                digest = str(item.get("digest") or "")
                if item.get("name") == asset and _SHA256_RE.fullmatch(digest.removeprefix("sha256:")):
                    return Release(tag, digest.removeprefix("sha256:"), DOWNLOAD_URL.format(version=tag, asset=asset))
            reason = f"release {tag} has no sha256 digest for {asset}; the release API format may have changed"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        reason = f"upstream release metadata is unreachable ({type(exc).__name__})"
    current = installed_version(settings, home)
    if current is None:
        raise RuntimeError(f"version 'latest' cannot be resolved ({reason}) and nothing is installed")
    return Release(current, None, None, f"{reason}; keeping {current}")


def render_config(settings: CodeServerSettings, home: Path) -> str:
    """code-server config.yaml: the only place port, bind address and auth are declared."""
    return yaml.safe_dump({
        "auth": settings.auth,
        "bind-addr": settings.bind_addr,
        "cert": False,
        "extensions-dir": str(_expand(settings.extensions_dir, home)),
        "disable-telemetry": True,
        "disable-update-check": True,
    }, sort_keys=False)


def config_exposure_problem(text: str) -> str | None:
    """None when a config keeps `auth: none` on loopback; otherwise the reason it is unsafe."""
    data = yaml.safe_load(text) or {}
    if data.get("auth") != "none":
        return None
    host = str(data.get("bind-addr", "")).rpartition(":")[0].strip("[]")
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        pass
    return f"auth: none with non-loopback bind-addr {data.get('bind-addr')!r}"


def safe_extract(archive: Path, destination: Path) -> Path:
    """Extract with the stdlib 'data' filter (no absolute paths, '..' or links escaping) and return the top dir."""
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(destination, filter="data")
    tops = [entry for entry in destination.iterdir() if entry.is_dir() and not entry.is_symlink()]
    if len(tops) != 1:
        raise ValueError("the archive must contain exactly one top-level directory")
    return tops[0]


def flip_current(dist_root: Path, version: str) -> bool:
    """Atomically point `current` at `<dist_root>/<version>`; False when it already does."""
    current = dist_root / "current"
    target = dist_root / version
    if current.is_symlink() and Path(os.readlink(current)) == target:
        return False
    staging = dist_root / f".current-{os.getpid()}"
    staging.unlink(missing_ok=True)
    staging.symlink_to(target)
    os.replace(staging, current)
    return True


def prune_versions(dist_root: Path, *, keep_old: int, protect: set[str]) -> list[str]:
    """Delete version directories beyond the newest `keep_old` that are neither protected nor symlinks."""
    candidates = [entry for entry in dist_root.iterdir()
                  if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith(".")
                  and entry.name != "current" and entry.name not in protect]
    candidates.sort(key=lambda entry: entry.stat().st_mtime, reverse=True)
    removed = []
    for entry in candidates[keep_old:]:
        shutil.rmtree(entry)
        removed.append(entry.name)
    return removed


@dataclass
class InstallResult:
    """What an install run changed; `restart_needed` asks the caller to SIGHUP the anchored agent."""

    version: str
    downloaded: bool = False
    flipped: bool = False
    config_written: bool = False
    settings_seeded: bool = False
    pruned: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def restart_needed(self) -> bool:
        return self.downloaded or self.flipped or self.config_written


def _sweep_leftovers(dist_root: Path, cache: Path, *, dry_run: bool = False) -> list[str]:
    """Remove (or list in dry_run) crashed code-server staging/download leftovers without following symlinks."""
    found: list[str] = []
    if dist_root.is_dir() and not dist_root.is_symlink():
        for entry in sorted(dist_root.iterdir(), key=lambda p: p.name):
            if entry.name.startswith((".stage-", ".current-")):
                found.append(entry.name)
                if not dry_run:
                    _remove_path_safe(entry)
    if cache.is_dir() and not cache.is_symlink():
        for entry in sorted(cache.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("code-server-") and entry.name.endswith((".tar.gz", ".part")):
                found.append(entry.name)
                if not dry_run:
                    _remove_path_safe(entry)
    return found


def install(
    settings: CodeServerSettings,
    *,
    home: Path,
    fetch_json: FetchJson,
    download: Download,
    dry_run: bool = False,
    machine: str | None = None,
) -> InstallResult:
    """Download (when needed), verify, unpack, flip `current`, prune versions and crash leftovers, and render config."""
    release = resolve_release(settings, home=home, fetch_json=fetch_json, machine=machine)
    dist_root = _expand(settings.dist_root, home)
    cache_dir = _expand(settings.cache_dir, home)
    result = InstallResult(release.version, notes=[release.note] if release.note else [])
    target = dist_root / release.version
    if not target.is_dir():
        if release.sha256 is None or release.url is None:
            raise RuntimeError(f"no checksum for {release.version}; refusing to download")
        result.downloaded = True
    if dry_run:
        result.flipped = installed_version(settings, home) != release.version
        result.config_written = _config_differs(settings, home)
        result.pruned = _sweep_leftovers(dist_root, cache_dir, dry_run=True)
        return result
    with file_lock(dist_root / ".install.lock"):
        leftovers = _sweep_leftovers(dist_root, cache_dir, dry_run=False)
        if not target.is_dir():
            result.downloaded = True
            _download_verified(release, dist_root, cache_dir, download)
        else:
            result.downloaded = False
        result.flipped = flip_current(dist_root, release.version)
        result.pruned = leftovers + prune_versions(
            dist_root,
            keep_old=settings.keep_old,
            protect={release.version, installed_version(settings, home) or ""},
        )
    rendered = render_config(settings, home)
    if _config_differs(settings, home):
        problem = config_exposure_problem(rendered)
        if problem:
            raise ValueError(problem)
        config = _expand(settings.config_path, home)
        config.parent.mkdir(parents=True, exist_ok=True)
        write_file_locked(config, rendered.encode(), file_mode=0o600)
        result.config_written = True
    result.settings_seeded = _seed_user_settings(settings, home)
    if not _expand(settings.extensions_dir, home).is_dir():
        result.notes.append(f"shared extensions directory {settings.extensions_dir} does not exist yet")
    return result


def _download_verified(release: Release, dist_root: Path, cache: Path, download: Download) -> None:
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / f"code-server-{release.version}.tar.gz"
    partial = archive.with_suffix(".part")
    staging: Path | None = None
    try:
        _remove_path_safe(partial)
        download(release.url or "", partial)
        if partial.is_symlink():
            raise ValueError(f"download target for {release.version} must not be a symlink")
        with partial.open("rb") as handle:
            got = hashlib.file_digest(handle, "sha256").hexdigest()
        if got != release.sha256:
            raise ValueError(f"checksum mismatch for {release.version}: expected {release.sha256}, got {got}")
        os.replace(partial, archive)
        dist_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".stage-", dir=dist_root))
        top = safe_extract(archive, staging)
        node = top / "lib" / "node"
        if not node.is_file() or not os.access(node, os.X_OK):
            raise ValueError("the archive has no bundled lib/node; the upstream layout changed")
        os.replace(top, dist_root / release.version)
    finally:
        if staging is not None:
            _remove_path_safe(staging)
        _remove_path_safe(partial)
        _remove_path_safe(archive)


def _config_differs(settings: CodeServerSettings, home: Path) -> bool:
    config = _expand(settings.config_path, home)
    return not config.is_file() or config.read_text() != render_config(settings, home)


def _user_settings_path(settings: CodeServerSettings, home: Path) -> Path:
    return _expand(settings.user_data_dir, home) / "User" / "settings.json"


def _seed_user_settings(settings: CodeServerSettings, home: Path) -> bool:
    if settings.settings_source is None:
        return False
    target = _user_settings_path(settings, home)
    if target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    write_file_locked(target, _expand(settings.settings_source, home).read_bytes(), file_mode=0o644)
    return True


def settings_drift(settings: CodeServerSettings, home: Path) -> str | None:
    """Unified diff between declared and on-disk user settings, or None; never writes."""
    if settings.settings_source is None:
        return None
    declared = _expand(settings.settings_source, home)
    actual = _user_settings_path(settings, home)
    if not actual.is_file():
        return None
    left, right = declared.read_text().splitlines(keepends=True), actual.read_text().splitlines(keepends=True)
    if left == right:
        return None
    return "".join(difflib.unified_diff(left, right, str(declared), str(actual)))


@dataclass
class CheckReport:
    """Read-only state of the install, config, listener and settings."""

    installed: str | None
    wanted: str | None
    listening: bool
    config_current: bool
    settings_diff: str | None
    notes: list[str] = field(default_factory=list)


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            return True
    except OSError:
        return False


def check(settings: CodeServerSettings, *, home: Path, fetch_json: FetchJson | None = None,
          machine: str | None = None) -> CheckReport:
    """Report installed vs wanted version, listener, config and settings drift without writing anything."""
    installed = installed_version(settings, home)
    wanted = None
    notes: list[str] = []
    if fetch_json is not None or settings.version != "latest":
        try:
            release = resolve_release(settings, home=home, fetch_json=fetch_json or (lambda url: {}), machine=machine)
            wanted = release.version
            if release.note:
                notes.append(release.note)
        except RuntimeError as exc:
            notes.append(str(exc))
    if wanted and installed != wanted:
        notes.append(f"installed {installed or 'nothing'}, wanted {wanted}")
    report = CheckReport(installed, wanted, _listening(settings.port), not _config_differs(settings, home),
                         settings_drift(settings, home), notes)
    if report.settings_diff:
        report.notes.append("user settings differ from the declared file; copy wanted changes back, nothing is overwritten")
    return report


def purge(settings: CodeServerSettings, *, home: Path) -> list[str]:
    """Delete the payload and download cache; the user data directory is never touched."""
    removed = []
    for path in (_expand(settings.dist_root, home), _expand(settings.cache_dir, home)):
        if _remove_path_safe(path):
            removed.append(str(path))
    return removed


def uninstall(adapter: Any, label: str) -> str:
    """Unload and delete the code-server LaunchAgent through the launchd adapter; the payload stays for rollback."""
    adapter.apply_action(PlanAction(op="remove", id=label, reason="code-server uninstall"))
    return f"{label} removed; the payload is kept (purge deletes it)"
