"""Install-once TCC anchor app bundle and a Full Disk Access probe that runs under it.

An ad-hoc signed bundle's identity is its code directory hash: rebuilding or
re-signing it voids the Full Disk Access grant. `install_anchor_app` therefore
creates the bundle only when it is absent and never touches an existing one;
replacing it requires an explicit `rebuild=True` and a new grant. Package
upgrades only replace the unsigned payload under the Homebrew prefix.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import plistlib
import shutil
import tempfile
from typing import Literal

from mpcore.launchd import LaunchdAdapter, ServiceSpec
from mpcore.process import ProcessResult, run_argv

from mphost.settings import (
    FULL_DISK_ACCESS_SETTINGS_URL,
    HOMEBREW_SRC_ENV,
    TCC_ANCHOR_BIN_ENV,
    AnchorAppSettings,
    expand,
)

RunnerFn = Callable[[Sequence[str]], ProcessResult]
ProbeVerdict = Literal["granted", "denied", "error"]
_PROBE_SCRIPT = 'ls "$1" >/dev/null 2>&1 && echo OK || echo DENIED'
# launchctl bootstrap rejects plists under $TMPDIR (/var/folders/...) with EIO; /tmp works.
_PROBE_PLIST_ROOT = "/tmp"


def render_info_plist(settings: AnchorAppSettings) -> bytes:
    """Info.plist for a background-only anchor bundle."""
    return plistlib.dumps({
        "CFBundleIdentifier": settings.bundle_id,
        "CFBundleName": settings.display_name,
        "CFBundleDisplayName": settings.display_name,
        "CFBundleExecutable": settings.executable_name,
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1",
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "LSBackgroundOnly": True,
        "NSHumanReadableCopyright": (
            "Stable responsible process for platform LaunchAgents. Signed once; "
            "rebuilding changes its identity and requires a new Full Disk Access grant."
        ),
    }, fmt=plistlib.FMT_XML, sort_keys=True)


@dataclass(frozen=True)
class AnchorAppStatus:
    """Read-only observation of the installed anchor bundle."""

    exists: bool
    signature_valid: bool
    identifier: str | None
    cdhash: str | None
    payload_matches: bool | None

    @property
    def usable(self) -> bool:
        return self.exists and self.signature_valid


def _codesign_details(app: Path, runner: RunnerFn) -> tuple[str | None, str | None]:
    result = runner(["/usr/bin/codesign", "-d", "--verbose=4", str(app)])
    identifier = cdhash = None
    for line in result.stderr.decode("utf-8", errors="replace").splitlines():
        key, _, value = line.partition("=")
        if key == "Identifier":
            identifier = value.strip()
        elif key == "CDHash":
            cdhash = value.strip()
    return identifier, cdhash


_DEFAULT_FORMULA_PAYLOAD_SUFFIX = "/opt/mactrl/libexec/tcc-anchor/tcc-anchor"


def resolve_anchor_payload(
    settings: AnchorAppSettings,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the compiled `tcc-anchor` payload binary, honoring `MACTRL_TCC_ANCHOR_BIN` fallback.

    When `settings.payload` already points to an executable file, it is returned directly.
    When `settings.payload` names the standard Homebrew formula path (`.../opt/mactrl/libexec/tcc-anchor/tcc-anchor`)
    and that path is absent (e.g. non-default Homebrew prefix), fall back to `MACTRL_TCC_ANCHOR_BIN`
    or `<MACTRL_HOMEBREW_SRC>/../tcc-anchor/tcc-anchor` if executable. Explicit custom paths that do not
    exist stay untouched so callers still fail loudly with `FileNotFoundError`.
    """
    configured = expand(settings.payload)
    if configured.is_file() and os.access(configured, os.X_OK):
        return configured
    if settings.payload.endswith(_DEFAULT_FORMULA_PAYLOAD_SUFFIX):
        source_env = os.environ if env is None else env
        candidates: list[Path] = []
        explicit = (source_env.get(TCC_ANCHOR_BIN_ENV) or "").strip()
        if explicit and "\x00" not in explicit:
            candidates.append(Path(explicit).expanduser())
        hb_src = (source_env.get(HOMEBREW_SRC_ENV) or "").strip()
        if hb_src and "\x00" not in hb_src:
            candidates.append(Path(hb_src).expanduser().parent / "tcc-anchor" / "tcc-anchor")
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
    return configured


def inspect_anchor_app(settings: AnchorAppSettings, *, runner: RunnerFn = run_argv) -> AnchorAppStatus:
    """Check existence, signature and identity without modifying anything."""
    app, executable = settings.app, settings.executable
    if not executable.is_file():
        return AnchorAppStatus(False, False, None, None, None)
    verify = runner(["/usr/bin/codesign", "--verify", "--strict", str(app)])
    identifier, cdhash = _codesign_details(app, runner)
    payload = resolve_anchor_payload(settings)
    matches = None
    if payload.is_file():
        matches = payload.read_bytes() == executable.read_bytes()
    return AnchorAppStatus(True, not verify.timed_out and verify.returncode == 0, identifier, cdhash, matches)


@dataclass(frozen=True)
class InstallOutcome:
    """Result of an install attempt: what changed and what the operator must do."""

    changed: bool
    message: str


def install_anchor_app(
    settings: AnchorAppSettings,
    *,
    rebuild: bool = False,
    runner: RunnerFn = run_argv,
) -> InstallOutcome:
    """Create and ad-hoc sign the anchor bundle once; leave an existing bundle byte-for-byte untouched."""
    app = settings.app
    if settings.executable.exists() and not rebuild:
        return InstallOutcome(False, f"{app} is present; it is never rebuilt or re-signed")
    payload = resolve_anchor_payload(settings)
    if not payload.is_file() or not os.access(payload, os.X_OK):
        raise FileNotFoundError(f"anchor payload is missing or not executable: {payload}")
    app.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".anchor-", dir=app.parent))
    try:
        bundle = staging / app.name
        macos = bundle / "Contents" / "MacOS"
        macos.mkdir(parents=True)
        shutil.copyfile(payload, macos / settings.executable_name)
        os.chmod(macos / settings.executable_name, 0o755)
        # A private, freshly created staging tree: the locked writer's companion lock file would
        # become an unsigned bundle subcomponent and fail code signing.
        (bundle / "Contents" / "Info.plist").write_bytes(render_info_plist(settings))
        sign = runner(["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", settings.bundle_id, str(bundle)])
        if sign.timed_out or sign.returncode != 0:
            raise RuntimeError(f"codesign failed: {sign.stderr.decode('utf-8', errors='replace').strip()}")
        verify = runner(["/usr/bin/codesign", "--verify", "--strict", str(bundle)])
        if verify.timed_out or verify.returncode != 0:
            raise RuntimeError("codesign verification of the new anchor bundle failed")
        if app.is_symlink():
            app.unlink()
        elif app.exists():
            shutil.rmtree(app)
        os.replace(bundle, app)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    verb = "Rebuilt" if rebuild else "Installed"
    return InstallOutcome(True, (
        f"{verb} {app}. Grant it Full Disk Access once in System Settings > Privacy & Security > "
        f"Full Disk Access ({FULL_DISK_ACCESS_SETTINGS_URL})."
    ))


@dataclass(frozen=True)
class ProbeResult:
    """Full Disk Access verdict measured by actually reading a protected path under the anchor."""

    verdict: ProbeVerdict
    detail: str


def probe_full_disk_access(
    settings: AnchorAppSettings,
    *,
    adapter_factory: Callable[[Path], LaunchdAdapter] | None = None,
    probe_root: str = _PROBE_PLIST_ROOT,
) -> ProbeResult:
    """Run a one-shot launchd job whose responsible process is the anchor and read a protected path.

    A missing grant may leave the job waiting on a consent prompt; the timeout
    counts as denied. The TCC database is read through the probe job only; this
    function never opens it directly.
    """
    workdir = Path(tempfile.mkdtemp(prefix="anchor-probe.", dir=probe_root))
    try:
        output = workdir / "out"
        spec = ServiceSpec(
            label=f"{settings.bundle_id}.fda-probe",
            program_arguments=[str(settings.executable), "--once", "--", "/bin/sh", "-c", _PROBE_SCRIPT, "sh",
                               str(expand(settings.fda_probe_path))],
            run_at_load=True,
            stdout_path=str(output),
        )
        adapter = adapter_factory(workdir) if adapter_factory else LaunchdAdapter(workdir)

        def answered() -> bool:
            return output.is_file() and output.stat().st_size > 0

        try:
            adapter.run_transient(spec, until=answered, timeout=settings.probe_timeout)
        except (RuntimeError, OSError) as exc:
            return ProbeResult("error", f"probe job could not run: {exc}")
        text = output.read_text(errors="replace").strip() if output.is_file() else ""
        if text == "OK":
            return ProbeResult("granted", f"{settings.app} can read {settings.fda_probe_path}")
        return ProbeResult("denied", (
            f"{settings.app} lacks Full Disk Access; grant it in System Settings > Privacy & Security > "
            f"Full Disk Access ({FULL_DISK_ACCESS_SETTINGS_URL})"
        ))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
