"""Okular printing through Ghostscript and CUPS, the private lpr shim, and the launcher app."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import fnmatch
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
from shutil import rmtree
import signal
import subprocess
import sys
import tempfile
from tempfile import mkdtemp
import tomllib
from typing import Any, Literal

import httpx

import mpcore
from mpcore.fs import ensure_local, find_app_bundle, read_plist_dict, strip_quarantine, write_file_locked
from mpcore.http_guard import EgressPolicy, ResolverFn, create_pinned_transport, resolve_egress_url
from mpcore.paths import state_dir as core_state_dir
from mpcore.plugin_manifest import build_wrapper_manifest
from mpcore.process import ProcessResult, run_argv

from ._pdf import _pdf_problem

LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework"
    "/Support/lsregister"
)
DEFAULT_OKULAR_INDEX_URL = "https://cdn.kde.org/ci-builds/graphics/okular/master/macos-{arch}/"
DEFAULT_OKULAR_APP = Path("/Applications/okular.app")
_LEGACY_VERSION_FILE_REL = Path(".local") / "share" / "macosconfigs" / "okular" / "version"
_HTTPS = EgressPolicy(allowed_schemes=frozenset({"https"}))
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_QUARANTINE_ATTR = "com.apple.quarantine"
_XATTR = "/usr/bin/xattr"
_Runner = Callable[[Sequence[str]], ProcessResult]


class InstallError(RuntimeError):
    """An Okular build or launcher could not be resolved, extracted, or swapped in."""


from ._paths import (
    _is_uv_python_site_packages,
    _stable_path,
    _standalone_import_roots_for,
    _uv_python_prefix_index,
)


def _standalone_import_roots() -> list[str]:
    return _standalone_import_roots_for(__file__)


def _strip_quarantine(path: Path, *, runner: _Runner = run_argv) -> bool:
    """Recursively delete `com.apple.quarantine` only when present; True when clean or stripped."""
    ok, _ = strip_quarantine(path, runner=runner)
    return ok


def _swap_in(source: Path, target: Path, *, runner: _Runner = run_argv) -> None:
    """Copy source beside target, then rename it into place; restore the old app on failure."""
    staging = target.with_name(f".{target.name}.mp-staging")
    backup = target.with_name(f".{target.name}.mp-backup")
    for leftover in (staging, backup):
        if leftover.is_symlink() or leftover.is_file():
            leftover.unlink()
        elif leftover.exists():
            rmtree(leftover)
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
        rmtree(backup)


@dataclass(frozen=True)
class PrintResult:
    submitted: bool
    stage: Literal["inspect", "convert", "submit"]
    process: ProcessResult | None
    staging_dir: Path | None
    reason: str | None = None


def _run(runner: _Runner, argv: list[str]) -> tuple[ProcessResult | None, str | None]:
    try:
        result = runner(argv)
    except OSError:
        return None, "process_start_failed"
    if result.timed_out:
        return result, "process_timed_out"
    if result.returncode != 0:
        return result, "process_failed"
    return result, None


class PrintBridge:
    """Own only bridge staging; never delete the caller's source document."""

    def __init__(self, runner: _Runner = run_argv) -> None:
        self._runner = runner

    def submit(
        self, job_path: Path, *, printer: str | None = None, discard_on_failure: bool = False,
    ) -> PrintResult:
        """Validate the PDF before CUPS; retain conversion artifacts on failure by default."""
        if printer is not None and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", printer):
            raise ValueError("Expected a CUPS printer queue name.")
        source = job_path.resolve(strict=True)
        with source.open("rb") as job:
            signature = job.read(5)
            if signature == b"%PDF-":
                problem = _pdf_problem(job)
                if problem is not None:
                    reason = "invalid_input_pdf" if problem == "invalid_pdf" else problem
                    return PrintResult(False, "inspect", None, None, reason)
            elif signature != b"%!PS-":
                raise ValueError("Print input must be PDF or PostScript.")
        staging = None
        submitted = False
        try:
            payload = source
            if signature == b"%!PS-":
                staging = Path(mkdtemp(prefix="mp-print-"))
                payload = staging / "job.pdf"
                result, reason = _run(self._runner, [
                    "gs", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite",
                    f"-sOutputFile={payload}", "-f", str(source),
                ])
                if reason is None:
                    try:
                        with payload.open("rb") as converted:
                            problem = _pdf_problem(converted)
                    except FileNotFoundError:
                        problem = "invalid_pdf"
                    reason = "invalid_converted_pdf" if problem == "invalid_pdf" else problem
                if reason is not None:
                    return PrintResult(False, "convert", result, None if discard_on_failure else staging, reason)
            options = [] if printer is None else ["-P", printer]
            result, reason = _run(self._runner, ["lpr", *options, str(payload)])
            submitted = reason is None
            retained = None if submitted or discard_on_failure else staging
            return PrintResult(submitted, "submit", result, retained, reason)
        finally:
            if staging is not None and (submitted or discard_on_failure):
                rmtree(staging)


SYSTEM_LPR = "/usr/bin/lpr"
PRINT_BIN_ENV = "MP_OKULAR_PRINT_BIN"
GHOSTSCRIPT_PATH_FILE = "ghostscript-path"
LAUNCHER_ASSET = ("assets", "okular", "Launcher.m")
# Kept from the original launcher: the com.adobe.pdf LaunchServices handler points at this id.
LAUNCHER_ID = "com.user.okularlauncher"
_VALUE_OPTIONS = "HUP#oCJT"
_FLAG_OPTIONS = "Ehlmpqr"


def parse_lpr_arguments(args: Sequence[str]) -> tuple[list[int], bool] | None:
    """Indices of file operands and whether `-r` was given; None for unknown or truncated options.

    Values of value-taking CUPS options (`-P`, `-#`, `-o`, `-J`, ...) are never treated as
    files, attached (`-Pqueue`, `-#2`) or separate (`-P queue`).
    """
    positions: list[int] = []
    remove = False
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            positions.extend(j for j in range(index + 1, len(args)) if args[j] != "-")
            break
        if not arg.startswith("-") or arg == "-":
            if arg != "-":
                positions.append(index)
        else:
            for offset, option in enumerate(arg[1:], 1):
                if option in _VALUE_OPTIONS:
                    if offset == len(arg) - 1:
                        index += 1
                        if index == len(args):
                            return None
                    break
                if option not in _FLAG_OPTIONS:
                    return None
                remove |= option == "r"
        index += 1
    return positions, remove


def _is_postscript(path: str) -> bool:
    try:
        with open(path, "rb") as stream:
            return stream.read(4) == b"%!PS"
    except OSError:
        return False


class PrintInterrupted(Exception):
    """SIGTERM or SIGHUP arrived; unwinding removes the private temporary PDFs."""


def run_supervised(argv: Sequence[str], *, quiet: bool) -> int:
    """Run a child without a timeout (print jobs take as long as they take); reap it before unwinding.

    quiet discards the child's output (Ghostscript); otherwise stdout/stderr stay attached (lpr).
    """
    sink = subprocess.DEVNULL if quiet else None
    child = subprocess.Popen(list(argv), stdout=sink, stderr=sink)
    try:
        return child.wait()
    except BaseException:
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        raise


def lpr_shim(args: Sequence[str], *, ghostscript: str | None,
             run: Callable[..., int] = run_supervised,
             execv: Callable[[str, list[str]], object] = os.execv, lpr: str = SYSTEM_LPR) -> int:
    """Convert PostScript operands to PDF with Ghostscript, then hand every argument to lpr.

    Non-PostScript jobs exec lpr unchanged. No document data or arguments are logged.
    """
    arguments = list(args)
    parsed = parse_lpr_arguments(arguments)
    originals = [] if parsed is None else [index for index in parsed[0] if _is_postscript(arguments[index])]
    if not originals:
        execv(lpr, [lpr, *arguments])
        return 127
    if not ghostscript or not os.path.isabs(ghostscript) or not os.access(ghostscript, os.X_OK):
        print("Okular printing: Ghostscript is unavailable; no job submitted.", file=sys.stderr)
        return 69
    with tempfile.TemporaryDirectory(prefix="okular-print-") as staging:
        forwarded = arguments.copy()
        for number, index in enumerate(originals):
            output = Path(staging) / f"page-set-{number}.pdf"
            code = run([ghostscript, "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dAutoRotatePages=/None",
                        "-sDEVICE=pdfwrite", f"-sOutputFile={output}", "-f",
                        str(Path(arguments[index]).absolute())], quiet=True)
            try:
                valid = output.read_bytes()[:5] == b"%PDF-"
            except OSError:
                valid = False
            if code != 0 or not valid:
                print("Okular printing: PostScript conversion failed; no job submitted.", file=sys.stderr)
                return 70
            forwarded[index] = str(output)
        code = run([lpr, *forwarded], quiet=False)
        if code == 0 and parsed is not None and parsed[1]:
            for index in originals:
                Path(arguments[index]).unlink(missing_ok=True)
        return code if code >= 0 else 128 - code


def _ghostscript_from_env() -> str | None:
    directory = os.environ.get(PRINT_BIN_ENV)
    if not directory:
        return None
    try:
        return (Path(directory) / GHOSTSCRIPT_PATH_FILE).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _interrupted(signum: int, _frame: object) -> None:
    raise PrintInterrupted(signum)


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: _Runner = run_argv,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
) -> int:
    """Entry point for CLI (`--wrapper-manifest`, `--config`, `update`, `launcher`) and bundled lpr shim."""
    tokens = list(sys.argv[1:] if argv is None else argv)
    if tokens and (
        tokens[0] in ("--wrapper-manifest", "--config", "update", "launcher")
        or tokens[0].startswith("--config=")
    ):
        return _cli_main(tokens, runner=runner, transport=transport, resolver=resolver)
    signal.signal(signal.SIGTERM, _interrupted)
    signal.signal(signal.SIGHUP, _interrupted)
    try:
        return lpr_shim(tokens, ghostscript=_ghostscript_from_env())
    except PrintInterrupted as error:
        return 128 + error.args[0]
    except KeyboardInterrupt:
        return 130
    except OSError:
        print("Okular printing: the print command failed.", file=sys.stderr)
        return 74


@dataclass(frozen=True)
class LauncherOutcome:
    status: Literal["current", "built"]
    app: Path


def launcher_source() -> bytes:
    """Objective-C source of the launcher."""
    return resources.files("macos_pdf_tools").joinpath(*LAUNCHER_ASSET).read_bytes()


def launcher_stamp(*, okular_bin: str, ghostscript: str, python: str) -> str:
    """Content hash of every input that shapes the deployed launcher."""
    digest = hashlib.sha256()
    for part in (launcher_source(), Path(__file__).read_bytes(), okular_bin.encode(), ghostscript.encode(),
                 python.encode(), os.pathsep.join(_standalone_import_roots()).encode()):
        digest.update(len(part).to_bytes(8, "big") + part)
    return digest.hexdigest()


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _shim_script(python: str, pythonpath: Sequence[str]) -> bytes:
    # -P keeps the working directory (where CUPS or Okular runs us) off sys.path.
    lines = [
        "#!/bin/sh",
        "set -eu",
        f'{PRINT_BIN_ENV}="$(/usr/bin/dirname "$0")"',
        f"export {PRINT_BIN_ENV}",
    ]
    if pythonpath:
        lines.append(f"PYTHONPATH={_quote(os.pathsep.join(pythonpath))}")
        lines.append("export PYTHONPATH")
    lines.append(f'exec {_quote(python)} -P -B -m macos_pdf_tools.okular "$@"')
    return ("\n".join(lines) + "\n").encode()


def launcher_is_current(app: Path, stamp: str) -> bool:
    """True when the bundle, its print-bin entries, and the stamp all match."""
    bin_dir = app / "Contents" / "Resources" / "print-bin"
    executables = [app / "Contents" / "MacOS" / "OkularLauncher", bin_dir / "lpr-cups", bin_dir / "lpr.cups",
                   bin_dir / "lpr"]
    try:
        stamp_ok = (app / "Contents" / "src_stamp").read_text(encoding="utf-8") == stamp
        gs_ok = bool((bin_dir / GHOSTSCRIPT_PATH_FILE).read_text(encoding="utf-8").strip())
    except OSError:
        return False
    return stamp_ok and gs_ok and all(os.access(path, os.X_OK) for path in executables)


def build_launcher(app: Path, *, okular_bin: str, ghostscript: str, python: str, runner: _Runner = run_argv,
                   staging_root: Path | None = None) -> LauncherOutcome:
    """Compile, assemble, ad-hoc sign, and register OkularLauncher.app; rebuild only on input change.

    Rebuilding replaces the ad-hoc signature, which revokes privacy grants, so an unchanged
    stamp leaves the app alone.
    """
    for value, label in ((okular_bin, "Okular executable"), (ghostscript, "Ghostscript"), (python, "Python")):
        if not os.path.isabs(value) or any(char in value for char in "\"\\\n"):
            raise InstallError(f"{label} path must be absolute and plain: {value!r}")
    stamp = launcher_stamp(okular_bin=okular_bin, ghostscript=ghostscript, python=python)
    if launcher_is_current(app, stamp):
        return LauncherOutcome("current", app)
    if staging_root is not None:
        staging_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=staging_root, prefix="mp-okular-launcher-") as work:
        source = Path(work) / "Launcher.m"
        source.write_bytes(launcher_source())
        bundle = Path(work) / "OkularLauncher.app"
        macos = bundle / "Contents" / "MacOS"
        print_bin = bundle / "Contents" / "Resources" / "print-bin"
        macos.mkdir(parents=True)
        print_bin.mkdir(parents=True)

        def run(argv: list[str], what: str) -> None:
            result = runner(argv)
            if result.timed_out or result.returncode != 0:
                raise InstallError(f"{what} failed.")

        run(["/usr/bin/clang", "-O3", "-fobjc-arc", "-framework", "AppKit", "-framework", "Foundation",
             "-framework", "CoreGraphics", "-framework", "ApplicationServices", f'-DOKULAR_BIN="{okular_bin}"',
             str(source), "-o", str(macos / "OkularLauncher")], "Compiling the launcher")
        info = {
            "CFBundleExecutable": "OkularLauncher", "CFBundleIdentifier": LAUNCHER_ID,
            "CFBundleName": "OkularLauncher", "CFBundlePackageType": "APPL", "LSUIElement": True,
            "NSHighResolutionCapable": True,
            "CFBundleDocumentTypes": [{"CFBundleTypeName": "PDF Document", "CFBundleTypeRole": "Editor",
                                       "LSItemContentTypes": ["com.adobe.pdf"]}],
        }
        (bundle / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
        (bundle / "Contents" / "src_stamp").write_text(stamp, encoding="utf-8")
        shim = print_bin / "lpr-cups"
        shim.write_bytes(_shim_script(python, _standalone_import_roots()))
        shim.chmod(0o755)
        # CUPS and Okular builds look up different historical names; all stay private.
        os.symlink("lpr-cups", print_bin / "lpr.cups")
        os.symlink("lpr-cups", print_bin / "lpr")
        (print_bin / GHOSTSCRIPT_PATH_FILE).write_text(ghostscript + "\n", encoding="utf-8")
        run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(bundle)], "Ad-hoc signing")
        _strip_quarantine(bundle, runner=runner)
        _swap_in(bundle, app, runner=runner)
    registered = runner([LSREGISTER, "-f", str(app)])
    if registered.timed_out or registered.returncode != 0:
        raise InstallError(f"lsregister could not register {app}; PDFs will not open through it.")
    return LauncherOutcome("built", app)


@dataclass(frozen=True)
class OkularUpdateOutcome:
    status: Literal["current", "installed", "planned"]
    version: str
    url: str
    target: Path
    warnings: tuple[str, ...] = ()


def _machine_arch(runner: _Runner = run_argv) -> Literal["arm64", "x86_64"]:
    probe = runner(["/usr/sbin/sysctl", "-in", "hw.optional.arm64"])
    if not probe.timed_out and probe.returncode == 0 and probe.stdout.strip() == b"1":
        return "arm64"
    if platform.machine() == "x86_64":
        return "x86_64"
    raise InstallError(f"Unsupported macOS architecture: {platform.machine()}")


def _egress_get(
    url: str,
    *,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
    max_redirects: int = 5,
    timeout: float = 60.0,
) -> httpx.Response:
    current = url
    for _ in range(max_redirects + 1):
        decision = resolve_egress_url(current, policy=_HTTPS, resolver=resolver)
        if not decision.allowed:
            raise InstallError(f"Blocked Okular egress URL {current}: {decision.reason}")
        active_transport = transport or create_pinned_transport(decision)
        with httpx.Client(transport=active_transport, follow_redirects=False, timeout=timeout) as client:
            resp = client.get(current)
        if resp.status_code in _REDIRECTS:
            location = resp.headers.get("location")
            if not location:
                raise InstallError(f"Redirect without Location from {current}")
            current = str(httpx.URL(current).join(location))
            continue
        resp.raise_for_status()
        return resp
    raise InstallError(f"Too many redirects fetching {url}")


def _egress_download(
    url: str,
    destination: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
    max_redirects: int = 5,
    timeout: float = 300.0,
) -> None:
    current = url
    for _ in range(max_redirects + 1):
        decision = resolve_egress_url(current, policy=_HTTPS, resolver=resolver)
        if not decision.allowed:
            raise InstallError(f"Blocked Okular download URL {current}: {decision.reason}")
        active_transport = transport or create_pinned_transport(decision)
        with httpx.Client(transport=active_transport, follow_redirects=False, timeout=timeout) as client:
            with client.stream("GET", current) as resp:
                if resp.status_code in _REDIRECTS:
                    location = resp.headers.get("location")
                    if not location:
                        raise InstallError(f"Redirect without Location from {current}")
                    current = str(httpx.URL(current).join(location))
                    continue
                resp.raise_for_status()
                with destination.open("wb") as handle:
                    for chunk in resp.iter_bytes(1 << 20):
                        handle.write(chunk)
                return
    raise InstallError(f"Too many redirects downloading {url}")


def _find_app_bundle(root: Path, glob: str = "*.app", *, max_depth: int = 4) -> Path | None:
    return find_app_bundle(root, glob, max_depth=max_depth)


def _bundle_id(app: Path) -> str:
    info = read_plist_dict(app / "Contents" / "Info.plist")
    value = info.get("CFBundleIdentifier", "") if info is not None else ""
    return value if isinstance(value, str) else ""


def _default_state_dir() -> Path:
    from mpcore.plugin_manifest import load_service_profile_yaml

    try:
        profile = load_service_profile_yaml()
    except Exception:
        profile = None
    state = getattr(profile, "state_dir", None) if profile is not None else None
    if isinstance(state, str) and state.strip():
        return Path(state).expanduser()
    return core_state_dir()


def _default_receipt_path(state_dir: Path | None = None) -> Path:
    base = state_dir.expanduser() if state_dir is not None else _default_state_dir()
    return base / "okular" / "okular.json"


def _read_receipt_version(
    receipt_path: Path,
    target: Path,
    *,
    legacy_version_path: Path | None = None,
) -> str | None:
    if not target.is_dir():
        return None
    try:
        data = json.loads(receipt_path.read_bytes())
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and Path(str(data.get("path", ""))) == target:
        version = data.get("version")
        if version:
            return str(version)
    if legacy_version_path is not None and target == DEFAULT_OKULAR_APP:
        try:
            legacy = legacy_version_path.read_text(encoding="utf-8").strip()
        except OSError:
            legacy = ""
        if legacy.isdigit():
            return legacy
    return None


def _format_index_url(index_url: str, arch: Literal["arm64", "x86_64"]) -> str:
    """Substitute `{arch}` in an index URL; leave plain URLs without `{arch}` untouched."""
    return index_url.replace("{arch}", arch)


def _find_dmg_in_html(html: str, arch: Literal["arm64", "x86_64"]) -> tuple[str, str] | None:
    pattern = re.compile(rf"okular-master-(\d+)-macos(?:-clang)?-{arch}\.dmg")
    builds = {match[0]: int(match[1]) for match in pattern.finditer(html)}
    if not builds:
        return None
    filename = max(builds, key=lambda name: (builds[name], name))
    return str(builds[filename]), filename


def resolve_latest_okular_dmg(
    index_url: str = DEFAULT_OKULAR_INDEX_URL,
    *,
    arch: Literal["arm64", "x86_64"],
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
) -> tuple[str, str]:
    """Return `(build_version, download_url)` for the newest KDE CI Okular DMG matching `arch`."""
    effective_url = _format_index_url(index_url, arch)
    try:
        html = _egress_get(effective_url, transport=transport, resolver=resolver).text
    except httpx.HTTPError as exc:
        raise InstallError(f"Failed to fetch Okular index {effective_url}: {exc}") from None
    found = _find_dmg_in_html(html, arch)
    if found is None and "{arch}" not in index_url and re.search(rf'href=["\']macos-{arch}/?["\']', html):
        effective_url = effective_url.rstrip("/") + f"/macos-{arch}/"
        try:
            html = _egress_get(effective_url, transport=transport, resolver=resolver).text
        except httpx.HTTPError as exc:
            raise InstallError(f"Failed to fetch Okular index {effective_url}: {exc}") from None
        found = _find_dmg_in_html(html, arch)
    if found is None:
        raise InstallError(f"No {arch} DMG listed at {effective_url}.")
    version, filename = found
    return version, effective_url.rstrip("/") + "/" + filename


def update_okular(
    *,
    target: Path = DEFAULT_OKULAR_APP,
    index_url: str = DEFAULT_OKULAR_INDEX_URL,
    receipt_path: Path | None = None,
    state_dir: Path | None = None,
    staging_root: Path | None = None,
    dry_run: bool = False,
    runner: _Runner = run_argv,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
) -> OkularUpdateOutcome:
    """Resolve and install the newest KDE CI Okular DMG using `mpcore.http_guard` + `httpx` + `run_argv`."""
    receipt = receipt_path if receipt_path is not None else _default_receipt_path(state_dir)
    legacy_path = (Path.home() / _LEGACY_VERSION_FILE_REL) if receipt_path is None else None
    arch = _machine_arch(runner)
    version, url = resolve_latest_okular_dmg(index_url, arch=arch, transport=transport, resolver=resolver)
    if _read_receipt_version(receipt, target, legacy_version_path=legacy_path) == version:
        return OkularUpdateOutcome("current", version, url, target)
    if dry_run:
        return OkularUpdateOutcome("planned", version, url, target)
    if staging_root is not None:
        staging_root.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = ["okular: the KDE CI index publishes no digest; integrity was not verified."]
    with tempfile.TemporaryDirectory(dir=staging_root, prefix="mp-okular-update-") as work_dir:
        work = Path(work_dir)
        archive = work / "okular.dmg"
        try:
            _egress_download(url, archive, transport=transport, resolver=resolver)
        except httpx.HTTPError as exc:
            raise InstallError(f"Download of {url} failed: {exc}") from None
        mount = work / "mount"
        unpacked = work / "unpacked"
        mount.mkdir()
        unpacked.mkdir()
        attached = runner(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", str(mount), str(archive)])
        if attached.timed_out or attached.returncode != 0:
            raise InstallError("hdiutil attach failed.")
        device = next((line.split()[0] for line in attached.stdout.decode("utf-8", errors="replace").splitlines()
                       if line.startswith("/dev/")), None)
        try:
            copied = runner(["/usr/bin/ditto", str(mount), str(unpacked)])
            if copied.timed_out or copied.returncode != 0:
                raise InstallError("ditto failed while unpacking Okular DMG.")
        finally:
            runner(["/usr/bin/hdiutil", "detach", device or str(mount)])
        extracted = _find_app_bundle(unpacked, "*.app")
        if extracted is None:
            raise InstallError(f"No .app bundle found in {url}.")
        _swap_in(extracted, target, runner=runner)
    if not _strip_quarantine(target, runner=runner):
        warnings.append(f"Run manually: xattr -dr {_QUARANTINE_ATTR} '{target}'")
    receipt.parent.mkdir(parents=True, exist_ok=True)
    payload = {"path": str(target), "version": version, "bundle_id": _bundle_id(target)}
    write_file_locked(receipt, json.dumps(payload).encode("utf-8"))
    return OkularUpdateOutcome("installed", version, url, target, tuple(warnings))


_MANIFEST_COMMANDS: tuple[dict[str, Any], ...] = (
    {
        "name": "okular-update",
        "entrypoint": "macos_pdf_tools.okular:main",
        "usage": (
            "okular-launcher update [--config PATH] [--target PATH] [--index-url URL] "
            "[--state-dir PATH] [--receipt PATH] [--dry-run] [--json]"
        ),
    },
    {
        "name": "okular-launcher",
        "entrypoint": "macos_pdf_tools.okular:main",
        "usage": (
            "okular-launcher launcher [--config PATH] [--app PATH] [--okular-bin PATH] "
            "[--ghostscript PATH] [--python PATH] [--dry-run] [--json]"
        ),
    },
)

_MANIFEST_REQUIRES: dict[str, list[str]] = {
    "brew_formulae": ["ghostscript"],
    "python": ["macos-pdf-tools>=0.1.0"],
}

_MANIFEST_PHASES: tuple[dict[str, Any], ...] = (
    {
        "name": "okular-update",
        "entrypoint": "macos_pdf_tools.okular:update_okular",
        "kind": "step",
        "title": "Okular nightly build",
        "description": "Okular macOS CI build updater",
        "argv": ["okular-launcher", "update", "--config", "{okular_config}"],
        "when_installed": "okular-launcher",
        "after": "rust",
        "before": "github-apps",
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
    {
        "name": "okular-launcher",
        "entrypoint": "macos_pdf_tools.okular:build_launcher",
        "kind": "step",
        "title": "Okular launcher app",
        "description": "OkularLauncher.app builder and print bridge",
        "argv": ["okular-launcher", "launcher", "--config", "{okular_config}"],
        "when_installed": "okular-launcher",
        "after": "sourceforge-apps",
        "before": ["docker", "pake"],
        "dry_run_args": ["--dry-run"],
        "json_args": ["--json"],
    },
)

_MANIFEST_WRAPPER_COMMANDS: dict[str, dict[str, Any]] = {
    "okular": {
        "argv": ["okular-launcher", "--config", "{okular_config}"],
        "when_installed": "okular-launcher",
        "description": "Okular macOS nightly updater and PDF launcher builder",
    },
    "okular-update": {
        "argv": ["okular-launcher", "update", "--config", "{okular_config}"],
        "when_installed": "okular-launcher",
        "description": "Update Okular.app from the KDE CI nightly index",
    },
    "okular-launcher": {
        "argv": ["okular-launcher", "launcher", "--config", "{okular_config}"],
        "when_installed": "okular-launcher",
        "description": "Build and register OkularLauncher.app with the private lpr bridge",
    },
}

_MANIFEST_SPEC: dict[str, Any] = {
    "name": "okular-launcher",
    "package": "macos_pdf_tools.okular",
    "description": "Okular macOS nightly updater, Objective-C PDF launcher builder, and Ghostscript/CUPS lpr shim.",
    "binary": "okular-launcher",
    "module": "macos_pdf_tools.okular",
    "cli_commands": _MANIFEST_COMMANDS,
    "phases": _MANIFEST_PHASES,
    "wrapper_commands": _MANIFEST_WRAPPER_COMMANDS,
    "requires": _MANIFEST_REQUIRES,
}


def wrapper_manifest() -> dict[str, Any]:
    """Return Okular macOS Launcher's declarative standalone wrapper manifest (pure data, no I/O)."""
    return build_wrapper_manifest(**_MANIFEST_SPEC)


def _find_ghostscript() -> str | None:
    found = shutil.which("gs")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/gs", "/usr/local/bin/gs"):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _load_okular_config(raw_path: str | None) -> dict[str, Any]:
    """Read optional TOML config (`target`, `index_url`); ignore unexpanded placeholders or absent files."""
    if not raw_path:
        return {}
    text = raw_path.strip()
    if not text or ("{" in text and "}" in text):
        return {}
    path = Path(text).expanduser()
    if not path.is_file():
        return {}
    try:
        ensure_local(path)
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise InstallError(f"Failed to read Okular config {path}: {exc}") from None
    return data if isinstance(data, dict) else {}


def _cli_main(
    tokens: Sequence[str],
    *,
    runner: _Runner = run_argv,
    transport: httpx.BaseTransport | None = None,
    resolver: ResolverFn | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="macos_pdf_tools.okular", description=__doc__)
    parser.add_argument("--wrapper-manifest", action="store_true", help="Print the wrapper manifest JSON and exit.")
    parser.add_argument("--config", default=None, help="Optional Okular TOML config (target, index_url).")
    sub = parser.add_subparsers(dest="command")

    upd = sub.add_parser("update", help="Update Okular.app from the KDE CI nightly index.")
    upd.add_argument("--config", default=argparse.SUPPRESS, help="Optional Okular TOML config (target, index_url).")
    upd.add_argument("--target", type=Path, default=None, help="Target okular.app path.")
    upd.add_argument("--index-url", default=None, help="KDE CI index URL (supports {arch}).")
    upd.add_argument("--state-dir", type=Path, default=None, help="Platform state directory for the default receipt.")
    upd.add_argument("--receipt", type=Path, default=None, help="Receipt JSON path.")
    upd.add_argument("--staging-root", type=Path, default=None, help="Temporary staging directory.")
    upd.add_argument("--dry-run", action="store_true", help="Check latest version without downloading.")
    upd.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    lnc = sub.add_parser("launcher", help="Build and register OkularLauncher.app with the private lpr bridge.")
    lnc.add_argument("--config", default=argparse.SUPPRESS, help="Optional Okular TOML config (target, index_url).")
    lnc.add_argument("--app", type=Path, default=Path.home() / "Applications" / "OkularLauncher.app",
                     help="Destination OkularLauncher.app path.")
    lnc.add_argument("--okular-bin", default=None, help="Absolute path to the Okular binary.")
    lnc.add_argument("--ghostscript", default=None, help="Absolute path to gs (auto-detected if omitted).")
    lnc.add_argument("--python", default=str(_stable_path(Path(sys.executable))),
                     help="Absolute path to Python for the lpr shim.")
    lnc.add_argument("--staging-root", type=Path, default=None, help="Temporary build staging directory.")
    lnc.add_argument("--dry-run", action="store_true", help="Check launcher stamp without compiling.")
    lnc.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON output.")

    args = parser.parse_args(list(tokens))
    if args.wrapper_manifest:
        print(json.dumps(wrapper_manifest(), ensure_ascii=False, indent=2), flush=True)
        return 0
    if args.command is None:
        parser.error("a subcommand is required (update, launcher, or --wrapper-manifest)")
    try:
        cfg = _load_okular_config(getattr(args, "config", None))
    except InstallError as exc:
        if getattr(args, "json_output", False):
            print(json.dumps({"status": "failed", "message": str(exc)}), flush=True)
        else:
            print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    cfg_target = Path(str(cfg["target"])).expanduser() if cfg.get("target") else DEFAULT_OKULAR_APP
    cfg_index_url = str(cfg["index_url"]) if cfg.get("index_url") else DEFAULT_OKULAR_INDEX_URL
    cfg_state_dir = Path(str(cfg["state_dir"])).expanduser() if cfg.get("state_dir") else None
    cfg_receipt = Path(str(cfg["receipt_path"])).expanduser() if cfg.get("receipt_path") else None
    if args.command == "update":
        target = args.target.expanduser() if args.target is not None else cfg_target
        index_url = args.index_url if args.index_url is not None else cfg_index_url
        state_dir = args.state_dir.expanduser() if args.state_dir is not None else cfg_state_dir
        receipt_path = args.receipt.expanduser() if args.receipt is not None else cfg_receipt
        try:
            outcome = update_okular(
                target=target,
                index_url=index_url,
                receipt_path=receipt_path,
                state_dir=state_dir,
                staging_root=args.staging_root.expanduser() if args.staging_root is not None else None,
                dry_run=args.dry_run,
                runner=runner,
                transport=transport,
                resolver=resolver,
            )
        except (InstallError, OSError) as exc:
            if args.json_output:
                print(json.dumps({"status": "failed", "message": str(exc)}), flush=True)
            else:
                print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        payload = {
            "status": "ok" if outcome.status == "current" else "changed",
            "outcome": outcome.status,
            "version": outcome.version,
            "url": outcome.url,
            "target": str(outcome.target),
            "warnings": list(outcome.warnings),
        }
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            if outcome.status == "current":
                print(f"Okular build {outcome.version} is current at {outcome.target}", flush=True)
            elif outcome.status == "planned":
                print(f"would install Okular build {outcome.version} from {outcome.url} into {outcome.target}", flush=True)
            else:
                print(f"installed Okular build {outcome.version} into {outcome.target}", flush=True)
            for warning in outcome.warnings:
                print(f"warning: {warning}", file=sys.stderr, flush=True)
        return 0
    if args.command == "launcher":
        okular_bin = args.okular_bin if args.okular_bin is not None else str(cfg_target / "Contents" / "MacOS" / "okular")
        ghostscript = args.ghostscript or _find_ghostscript()
        if not ghostscript:
            msg = "Ghostscript (gs) not found; pass --ghostscript PATH."
            if args.json_output:
                print(json.dumps({"status": "failed", "message": msg}), flush=True)
            else:
                print(f"ERROR: {msg}", file=sys.stderr, flush=True)
            return 1
        app = args.app.expanduser()
        if args.dry_run:
            stamp = launcher_stamp(okular_bin=okular_bin, ghostscript=ghostscript, python=args.python)
            current = launcher_is_current(app, stamp)
            payload = {
                "status": "ok" if current else "changed",
                "dry_run": True,
                "current": current,
                "app": str(app),
            }
            if args.json_output:
                print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
            else:
                print(f"{app} is current" if current else f"would build {app}", flush=True)
            return 0
        try:
            outcome = build_launcher(
                app,
                okular_bin=okular_bin,
                ghostscript=ghostscript,
                python=args.python,
                runner=runner,
                staging_root=args.staging_root.expanduser() if args.staging_root is not None else None,
            )
        except (InstallError, OSError) as exc:
            if args.json_output:
                print(json.dumps({"status": "failed", "message": str(exc)}), flush=True)
            else:
                print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        payload = {
            "status": "ok" if outcome.status == "current" else "changed",
            "outcome": outcome.status,
            "app": str(outcome.app),
        }
        if args.json_output:
            print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        else:
            print(f"{outcome.app} ({outcome.status})", flush=True)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
