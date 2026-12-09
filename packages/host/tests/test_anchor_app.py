"""Install-once anchor bundle, identity inspection, and the Full Disk Access probe."""

from __future__ import annotations

import os
from pathlib import Path
import plistlib
import shutil
import subprocess

import pytest

from mpcore.launchd import LaunchdAdapter

from mphost.anchor_app import inspect_anchor_app, install_anchor_app, probe_full_disk_access, render_info_plist
from mphost.settings import AnchorAppSettings
from mphost_fakes import FakeLaunchctl, result

ANCHOR_SOURCE = Path(__file__).resolve().parents[3] / "native" / "tcc-anchor" / "tcc_anchor.c"


def _settings(tmp_path: Path, payload: Path) -> AnchorAppSettings:
    return AnchorAppSettings(app_path=str(tmp_path / "Applications" / "Example Host.app"),
                             executable_name="example-host", bundle_id="org.example.host",
                             display_name="Example Host", payload=str(payload), fda_probe_path=str(tmp_path / "prot"))


def _payload(tmp_path: Path, body: bytes = b"#!/bin/sh\nexit 0\n") -> Path:
    payload = tmp_path / "payload" / "tcc-anchor"
    payload.parent.mkdir(exist_ok=True)
    payload.write_bytes(body)
    payload.chmod(0o755)
    return payload


class FakeCodesign:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv[1] == "-d":
            return result(argv, stderr=b"Executable=/x\nIdentifier=org.example.host\nCDHash=abc123\n")
        return result(argv)


def test_install_creates_bundle_once_and_never_resigns(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _payload(tmp_path))
    codesign = FakeCodesign()
    first = install_anchor_app(settings, runner=codesign)
    assert first.changed and "Full Disk Access" in first.message
    exe = settings.executable
    assert exe.read_bytes() == b"#!/bin/sh\nexit 0\n" and os.access(exe, os.X_OK)
    info = plistlib.loads((settings.app / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == "org.example.host" and info["CFBundleExecutable"] == "example-host"
    assert info["LSBackgroundOnly"] is True
    assert ["/usr/bin/codesign", "--force", "--sign", "-", "--identifier", "org.example.host"] == codesign.calls[0][:6]
    stamp = exe.stat()
    _payload(tmp_path, b"#!/bin/sh\nexit 1\n")
    codesign.calls.clear()
    second = install_anchor_app(settings, runner=codesign)
    assert not second.changed and codesign.calls == []
    after = exe.stat()
    assert (after.st_ino, after.st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)
    status = inspect_anchor_app(settings, runner=codesign)
    assert status.usable and status.identifier == "org.example.host" and status.cdhash == "abc123"
    assert status.payload_matches is False
    rebuilt = install_anchor_app(settings, rebuild=True, runner=codesign)
    assert rebuilt.changed and rebuilt.message.startswith("Rebuilt") and exe.read_bytes().endswith(b"exit 1\n")


def test_failed_signing_leaves_no_partial_bundle(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _payload(tmp_path))

    def failing(argv):
        return result(argv, stderr=b"signing failed", rc=1)

    with pytest.raises(RuntimeError, match="codesign failed"):
        install_anchor_app(settings, runner=failing)
    assert not settings.app.exists()
    assert list((tmp_path / "Applications").iterdir()) == []


def test_missing_payload_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        install_anchor_app(_settings(tmp_path, tmp_path / "absent"), runner=FakeCodesign())


@pytest.mark.skipif(not shutil.which("codesign") or not shutil.which("cc"), reason="needs cc and codesign")
def test_real_build_and_adhoc_signature_of_a_disposable_bundle(tmp_path: Path) -> None:
    payload = tmp_path / "payload" / "tcc-anchor"
    payload.parent.mkdir()
    subprocess.run(["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-o", str(payload), str(ANCHOR_SOURCE)],
                   check=True, timeout=60)
    settings = _settings(tmp_path, payload)
    install_anchor_app(settings)
    status = inspect_anchor_app(settings)
    assert status.usable and status.identifier == "org.example.host" and status.cdhash
    once = subprocess.run([str(settings.executable), "--once", "--", "/bin/sh", "-c", "exit 4"], timeout=10)
    assert once.returncode == 4
    # Negative control: modifying the signed bundle breaks verification.
    with settings.executable.open("ab") as handle:
        handle.write(b"\0")
    assert not inspect_anchor_app(settings).signature_valid


@pytest.mark.parametrize("answer,verdict", [(b"OK\n", "granted"), (b"DENIED\n", "denied"), (None, "denied")])
def test_probe_reads_protected_path_under_the_anchor(tmp_path: Path, answer, verdict) -> None:
    settings = _settings(tmp_path, _payload(tmp_path)).model_copy(update={"probe_timeout": 0.5})
    fake = FakeLaunchctl()
    seen: list[dict] = []

    def on_bootstrap(target: str, plist: dict) -> None:
        seen.append(plist)
        if answer is not None:
            Path(plist["StandardOutPath"]).write_bytes(answer)

    fake.on_bootstrap = on_bootstrap
    outcome = probe_full_disk_access(settings, probe_root=str(tmp_path),
                                     adapter_factory=lambda d: LaunchdAdapter(d, runner=fake, uid=501, sleep=lambda s: None))
    assert outcome.verdict == verdict
    args = seen[0]["ProgramArguments"]
    assert args[:3] == [str(settings.executable), "--once", "--"] and args[-1] == str(tmp_path / "prot")
    assert fake.calls[-1][1] == "bootout" and "gui/501/org.example.host.fda-probe" not in fake.jobs
    assert not any(p.name.startswith("anchor-probe.") for p in tmp_path.iterdir())


def test_probe_reports_errors_instead_of_a_verdict(tmp_path: Path) -> None:
    settings = _settings(tmp_path, _payload(tmp_path))

    def broken(argv):
        if argv[1] == "bootstrap":
            return result(argv, stderr=b"Bootstrap failed: 1: Operation not permitted", rc=1)
        return FakeLaunchctl()(argv)

    outcome = probe_full_disk_access(settings, probe_root=str(tmp_path),
                                     adapter_factory=lambda d: LaunchdAdapter(d, runner=broken, uid=501))
    assert outcome.verdict == "error" and "Operation not permitted" in outcome.detail


def test_info_plist_is_background_only() -> None:
    info = plistlib.loads(render_info_plist(AnchorAppSettings()))
    assert info["LSUIElement"] is True and info["CFBundlePackageType"] == "APPL"


def test_install_anchor_app_unlinks_symlink_instead_of_rmtree(tmp_path: Path) -> None:
    outside = tmp_path / "outside-bundle"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe")
    settings = _settings(tmp_path, _payload(tmp_path))
    settings.app.parent.mkdir(parents=True, exist_ok=True)
    settings.app.symlink_to(outside, target_is_directory=True)
    outcome = install_anchor_app(settings, rebuild=True, runner=FakeCodesign())
    assert outcome.changed
    assert not settings.app.is_symlink() and settings.app.is_dir()
    assert (outside / "keep.txt").read_text() == "safe"


def test_tcc_anchor_payload_locates_binary_via_env_when_running_from_user_uv_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running mactrl from ~/.local/bin/python3 locates Homebrew's tcc-anchor via MACTRL_TCC_ANCHOR_BIN."""
    import sys
    from mphost.anchor_app import resolve_anchor_payload
    from mphost.settings import default_tcc_anchor_payload

    fake_uv_py = tmp_path / "home" / ".local" / "bin" / "python3"
    fake_uv_py.parent.mkdir(parents=True)
    fake_uv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(fake_uv_py))

    anchor_bin = tmp_path / "custom-brew" / "opt" / "mactrl" / "libexec" / "tcc-anchor" / "tcc-anchor"
    anchor_bin.parent.mkdir(parents=True)
    anchor_bin.write_bytes(b"#!/bin/sh\nexit 0\n")
    anchor_bin.chmod(0o755)
    monkeypatch.setenv("MACTRL_TCC_ANCHOR_BIN", str(anchor_bin))

    # 1. Default AnchorAppSettings() picks up MACTRL_TCC_ANCHOR_BIN automatically.
    assert default_tcc_anchor_payload() == str(anchor_bin)
    default_settings = AnchorAppSettings(
        app_path=str(tmp_path / "Applications" / "UV Host.app"),
        executable_name="uv-host",
        bundle_id="org.example.uvhost",
        display_name="UV Host",
    )
    assert default_settings.payload == str(anchor_bin)
    outcome = install_anchor_app(default_settings, runner=FakeCodesign())
    assert outcome.changed and default_settings.executable.read_bytes() == b"#!/bin/sh\nexit 0\n"
    assert inspect_anchor_app(default_settings, runner=FakeCodesign()).payload_matches is True

    # 2. A host.yaml pointing at a missing default Homebrew formula path falls back to MACTRL_TCC_ANCHOR_BIN.
    formula_default_settings = AnchorAppSettings(
        app_path=str(tmp_path / "Applications" / "Fallback Host.app"),
        executable_name="fallback-host",
        bundle_id="org.example.fbhost",
        display_name="Fallback Host",
        payload=str(tmp_path / "absent-brew" / "opt" / "mactrl" / "libexec" / "tcc-anchor" / "tcc-anchor"),
    )
    assert resolve_anchor_payload(formula_default_settings) == anchor_bin
    fb_outcome = install_anchor_app(formula_default_settings, runner=FakeCodesign())
    assert fb_outcome.changed and formula_default_settings.executable.read_bytes() == b"#!/bin/sh\nexit 0\n"

    # 3. Explicit nonexistent custom payload path STILL fails loudly with FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        install_anchor_app(_settings(tmp_path, tmp_path / "explicit-absent"), runner=FakeCodesign())


