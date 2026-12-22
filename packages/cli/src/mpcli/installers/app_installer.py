"""App-bundle install transaction (download, verify, extract, swap, receipt) and release resolvers."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import tempfile
from typing import Literal, Protocol

import httpx
from lxml import etree
from pydantic import BaseModel, ConfigDict, ValidationError

from mpcore.fs import find_app_bundle, read_plist_dict, write_file_locked
from mpcore.process import ProcessResult, run_argv

from mpcli.quarantine import strip_quarantine

Arch = Literal["arm64", "x86_64"]
ArchiveType = Literal["zip", "dmg"]
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework"
              "/Support/lsregister")
_MRSS = "{http://video.search.yahoo.com/mrss/}"
_Runner = Callable[[Sequence[str]], ProcessResult]


class InstallError(RuntimeError):
    """A release could not be resolved, verified, extracted, or swapped in."""


class Fetcher(Protocol):
    """HTTP access used by installers; tests inject fakes."""

    def text(self, url: str, headers: dict[str, str] | None = None) -> str: ...

    def download(self, url: str, destination: Path) -> None: ...


class HttpFetcher:
    """httpx-backed fetcher that follows redirects and streams downloads to disk."""

    def __init__(self, *, timeout: float = 60.0) -> None:
        self._timeout = httpx.Timeout(timeout, read=300.0)

    def text(self, url: str, headers: dict[str, str] | None = None) -> str:
        """GET a small text document."""
        response = httpx.get(url, headers=headers, follow_redirects=True, timeout=self._timeout)
        response.raise_for_status()
        return response.text

    def download(self, url: str, destination: Path) -> None:
        """Stream a release asset into destination."""
        with httpx.stream("GET", url, follow_redirects=True, timeout=self._timeout) as response:
            response.raise_for_status()
            with destination.open("wb") as handle:
                for chunk in response.iter_bytes(1 << 20):
                    handle.write(chunk)


def machine_arch(runner: _Runner = run_argv) -> Arch:
    """Hardware architecture from `sysctl hw.optional.arm64` (correct under Rosetta), else uname."""
    probe = runner(["/usr/sbin/sysctl", "-in", "hw.optional.arm64"])
    if not probe.timed_out and probe.returncode == 0 and probe.stdout.strip() == b"1":
        return "arm64"
    if platform.machine() == "x86_64":
        return "x86_64"
    raise InstallError(f"Unsupported macOS architecture: {platform.machine()}")


@dataclass(frozen=True)
class ReleaseAsset:
    version: str
    url: str
    filename: str
    digest: tuple[str, str] | None = None


@dataclass(frozen=True)
class AppTarget:
    name: str
    path: Path
    archive_type: ArchiveType
    app_glob: str = "*.app"


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    version: str
    bundle_id: str = ""


@dataclass(frozen=True)
class InstallOutcome:
    name: str
    status: Literal["current", "installed"]
    version: str
    warnings: tuple[str, ...] = ()


def github_latest_asset(repo: str, asset_regex: str, fetcher: Fetcher) -> ReleaseAsset:
    """Pick the first asset of the latest GitHub release whose name matches the regex."""
    payload = json.loads(fetcher.text(f"https://api.github.com/repos/{repo}/releases/latest",
                                      {"Accept": "application/vnd.github+json"}))
    pattern = re.compile(asset_regex)
    for asset in payload.get("assets", []) if isinstance(payload, dict) else []:
        name = str(asset.get("name", ""))
        if pattern.search(name):
            tag, url = str(payload.get("tag_name", "")), str(asset.get("browser_download_url", ""))
            if not tag or not url:
                break
            digest = str(asset.get("digest") or "")
            algo, _, value = digest.partition(":")
            return ReleaseAsset(tag, url, name, (algo.lower(), value.lower()) if value else None)
    raise InstallError(f"No release asset of {repo} matches {asset_regex!r}.")


def sourceforge_latest_asset(slug: str, path_scope: str, asset_regex: str, fetcher: Fetcher) -> ReleaseAsset:
    """Pick the newest matching file from a SourceForge project RSS feed (with its MD5)."""
    url = f"https://sourceforge.net/projects/{slug}/rss" + (f"?path={path_scope}" if path_scope else "")
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    try:
        root = etree.fromstring(fetcher.text(url).encode("utf-8"), parser)
    except etree.XMLSyntaxError:
        raise InstallError(f"Malformed SourceForge RSS for {slug}.") from None
    pattern = re.compile(asset_regex)
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        filename = title.rsplit("/", 1)[-1]
        if not filename or not pattern.search(filename):
            continue
        link = (item.findtext("link") or "").strip()
        md5 = next((node.text.strip() for node in item.iter(f"{_MRSS}hash")
                    if node.get("algo", "").lower() == "md5" and node.text), "")
        if not link:
            break
        return ReleaseAsset(filename, link, filename, ("md5", md5.lower()) if md5 else None)
    raise InstallError(f"No SourceForge file of {slug} matches {asset_regex!r}.")


def _digest_ok(path: Path, digest: tuple[str, str]) -> bool:
    algo, expected = digest
    if algo not in ("sha256", "md5"):
        raise InstallError(f"Unsupported digest algorithm {algo!r}.")
    hasher = hashlib.new(algo)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest() == expected


def bundle_id(app: Path) -> str:
    """CFBundleIdentifier from an app's Info.plist, or an empty string."""
    info = read_plist_dict(app / "Contents" / "Info.plist")
    value = info.get("CFBundleIdentifier", "") if info is not None else ""
    return value if isinstance(value, str) else ""


def find_app(root: Path, glob: str, *, max_depth: int = 4) -> Path | None:
    """First directory (sorted, breadth-first, up to max_depth) whose name matches glob."""
    return find_app_bundle(root, glob, max_depth=max_depth)


@contextmanager
def mounted_dmg(image: Path, runner: _Runner, *, mount_point: Path | None = None, quiet: bool = False) -> Iterator[Path]:
    """Attach a DMG image read-only under a temporary or caller mount point and always detach on exit."""
    mount = Path(tempfile.mkdtemp(prefix="mp-dmg-")) if mount_point is None else mount_point
    if mount_point is not None:
        mount.mkdir(exist_ok=True)
    q = ("-quiet",) if quiet else ()
    try:
        attached = runner(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", *q, "-mountpoint", str(mount), str(image)])
        if attached.timed_out or attached.returncode != 0:
            detail = attached.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise InstallError("/usr/bin/hdiutil failed" + (f": {detail[-1]}" if detail else ""))
        device = next((ln.split()[0] for ln in attached.stdout.decode("utf-8", errors="replace").splitlines() if ln.startswith("/dev/")), None)
        try:
            yield mount
        finally:
            runner(["/usr/bin/hdiutil", "detach", device or str(mount), *q])
    finally:
        if mount_point is None:
            shutil.rmtree(mount, ignore_errors=True)


def swap_in(source: Path, target: Path, *, runner: _Runner = run_argv) -> None:
    """Copy source beside target, then rename it into place; restore the old app on failure."""
    # Stage beside the target so both renames stay on one filesystem.
    staging = target.with_name(f".{target.name}.mp-staging")
    backup = target.with_name(f".{target.name}.mp-backup")
    for leftover in (staging, backup):
        if leftover.is_symlink() or leftover.is_file():
            leftover.unlink()
        elif leftover.exists():
            shutil.rmtree(leftover)
    target.parent.mkdir(parents=True, exist_ok=True)
    copied = runner(["/usr/bin/ditto", str(source), str(staging)])
    if copied.timed_out or copied.returncode != 0:
        raise InstallError(f"Could not stage {source.name} beside {target}.")
    if target.exists() or target.is_symlink():
        os.rename(target, backup)
    try:
        os.rename(staging, target)
    except OSError as exc:
        if (backup.exists() or backup.is_symlink()) and not target.exists():
            os.rename(backup, target)
            raise InstallError(f"Could not place the new app at {target}; the previous app was restored.") from exc
        raise InstallError(f"Could not place the new app at {target}; the previous app is at {backup}.") from exc
    if backup.is_symlink() or backup.is_file():
        backup.unlink()
    elif backup.exists():
        shutil.rmtree(backup)


class AppBundleInstaller:
    """Stage, verify, and atomically swap app bundles; receipts prove ownership for removal."""

    def __init__(self, receipts: Path, *, fetcher: Fetcher | None = None, runner: _Runner = run_argv,
                 staging_root: Path | None = None, lsregister: str = LSREGISTER) -> None:
        self.receipts = receipts
        self._fetcher = fetcher or HttpFetcher()
        self._runner = runner
        self._staging_root = staging_root
        self._lsregister = lsregister

    @property
    def fetcher(self) -> Fetcher:
        """The HTTP fetcher used for release metadata and downloads."""
        return self._fetcher

    def _receipt_path(self, name: str) -> Path:
        return self.receipts / f"{name}.json"

    def receipt(self, name: str) -> Receipt | None:
        """The stored receipt for an app name, or None when absent or unreadable."""
        try:
            return Receipt.model_validate_json(self._receipt_path(name).read_bytes())
        except (OSError, ValidationError):
            return None

    def installed_version(self, target: AppTarget) -> str | None:
        """Recorded version when the receipt matches the target path and the app exists."""
        receipt = self.receipt(target.name)
        if receipt is None or Path(receipt.path) != target.path or not target.path.is_dir():
            return None
        return receipt.version or None

    def _run(self, argv: Sequence[str]) -> ProcessResult:
        result = self._runner(list(argv))
        if result.timed_out or result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise InstallError(f"{argv[0]} failed" + (f": {detail[-1]}" if detail else ""))
        return result

    def _extract(self, archive: Path, archive_type: ArchiveType, work: Path) -> Path:
        unpacked = work / "unpacked"
        unpacked.mkdir()
        if archive_type == "zip":
            self._run(["/usr/bin/ditto", "-x", "-k", str(archive), str(unpacked)])
            return unpacked
        with mounted_dmg(archive, self._runner, mount_point=work / "mount") as mount:
            self._run(["/usr/bin/ditto", str(mount), str(unpacked)])
        return unpacked

    def install(self, target: AppTarget, asset: ReleaseAsset) -> InstallOutcome:
        """Install asset unless the receipt already records its version at the same path."""
        if self.installed_version(target) == asset.version:
            return InstallOutcome(target.name, "current", asset.version)
        warnings: list[str] = []
        root = self._staging_root
        if root is not None:
            root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root, prefix=f"mp-{target.name}-") as staging:
            work = Path(staging)
            archive = work / f"archive.{target.archive_type}"
            try:
                self._fetcher.download(asset.url, archive)
            except httpx.HTTPError as exc:
                raise InstallError(f"Download of {asset.url} failed: {exc}") from None
            if asset.digest is None:
                warnings.append(f"{target.name}: the release publishes no digest; integrity was not verified.")
            elif not _digest_ok(archive, asset.digest):
                raise InstallError(f"{target.name}: {asset.digest[0]} mismatch for {asset.filename}; nothing changed.")
            extracted = find_app(self._extract(archive, target.archive_type, work), target.app_glob)
            if extracted is None:
                raise InstallError(f"{target.name}: no app matching {target.app_glob!r} in {asset.filename}.")
            swap_in(extracted, target.path, runner=self._runner)
        outcome = strip_quarantine(target.path, runner=self._runner)
        if outcome.status == "failed":
            warnings.append(outcome.detail)
        previous = self.receipt(target.name)
        receipt = Receipt(path=str(target.path), version=asset.version, bundle_id=bundle_id(target.path))
        write_file_locked(self._receipt_path(target.name), receipt.model_dump_json().encode("utf-8"))
        if previous is not None and Path(previous.path) != target.path and Path(previous.path).exists():
            warnings.append(f"{target.name}: moved from {previous.path}; the old copy is no longer managed and was kept.")
        return InstallOutcome(target.name, "installed", asset.version, tuple(warnings))

    def _removable_without_sudo(self, app: Path) -> bool:
        if not os.access(app.parent, os.W_OK):
            return False
        if app.is_symlink():
            return True
        uid = os.getuid()
        unreadable = False

        def _on_walk_error(_exc: OSError) -> None:
            nonlocal unreadable
            unreadable = True

        for directory, _, _ in os.walk(app, onerror=_on_walk_error):
            if unreadable:
                return False
            try:
                info = os.lstat(directory)
            except OSError:
                return False
            if info.st_uid != uid or not os.access(directory, os.W_OK):
                return False
        return not unreadable

    def prune(self, declared_paths: Iterable[Path]) -> tuple[list[str], list[str]]:
        """Remove receipt-owned apps no longer declared; keep anything whose bundle id changed."""
        declared = {Path(path) for path in declared_paths}
        removed: list[str] = []
        warnings: list[str] = []
        if not self.receipts.is_dir():
            return removed, warnings
        for receipt_file in sorted(self.receipts.glob("*.json")):
            receipt = self.receipt(receipt_file.stem)
            if receipt is None or Path(receipt.path) in declared:
                continue
            app = Path(receipt.path)
            if app.is_symlink():
                warnings.append(f"{app}: path is a symlink rather than an app bundle; unlinked without deleting target.")
                try:
                    app.unlink()
                except OSError as exc:
                    warnings.append(f"{app} symlink could not be unlinked ({exc.strerror}); receipt kept.")
                    continue
                removed.append(str(app))
                receipt_file.unlink()
                continue
            if app.exists():
                current = bundle_id(app)
                if not receipt.bundle_id or current != receipt.bundle_id:
                    warnings.append(f"{app}: bundle id {current!r} does not match the recorded "
                                    f"{receipt.bundle_id!r}; not removed.")
                    receipt_file.unlink()
                    continue
                self._runner([self._lsregister, "-u", str(app)])
                if self._removable_without_sudo(app):
                    try:
                        shutil.rmtree(app)
                    except OSError as exc:
                        warnings.append(f"{app} could not be removed ({exc.strerror}); receipt kept, retried next run.")
                        continue
                else:
                    result = self._runner(["/usr/bin/sudo", "-n", "/bin/rm", "-rf", str(app)])
                    if result.timed_out or result.returncode != 0:
                        warnings.append(f"{app} needs administrator rights; receipt kept. Run: sudo rm -rf '{app}'")
                        continue
                removed.append(str(app))
            receipt_file.unlink()
        return removed, warnings
