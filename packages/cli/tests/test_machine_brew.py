"""Homebrew phase, declaration, registration, and Caskroom upkeep tests with a fake brew."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import tomllib

import pytest

from machine_fakes import FakeRunner, make_profile, result
from mpcli import brew
from mpcli.brew import BrewError, HomebrewDeclaration, parse_bundle_dump

BREW = "/fake/bin/brew"
DUMP = '''tap "acme/tools", trusted: true
# A described formula
brew "jq"
brew "acme/tools/widget", trusted: true
brew "svc", restart_service: :changed
cask "viewer"
vscode "pub.ext"
'''


@pytest.fixture(autouse=True)
def fake_brew(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(brew, "find_brew", lambda: BREW)


def _packages(tmp_path, **declaration):
    packages = tmp_path / "packages"
    packages.mkdir(exist_ok=True)
    if declaration:
        lines = [f"{key} = {json.dumps(value)}" for key, value in declaration.items()]
        (packages / "homebrew.toml").write_text("\n".join(lines) + "\n")
    return packages


def _dump_handler(text):
    def handle(argv, _):
        target = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--file="))
        Path(target).write_text(text)
        return result(argv)
    return handle


def test_dump_round_trips_through_the_rendered_brewfile():
    declaration, warnings = parse_bundle_dump(DUMP + 'mas "App", id: 1\nnpm "corepack"\n')
    assert declaration.taps == ["acme/tools"] and declaration.trusted == ["acme/tools", "acme/tools/widget"]
    assert declaration.restart_service == ["svc"] and declaration.extra_lines == ['mas "App", id: 1']
    assert any("npm" in warning for warning in warnings)
    rendered = declaration.render_brewfile()
    assert 'brew "svc", restart_service: :changed' in rendered and 'brew "acme/tools/widget", trusted: true' in rendered
    assert 'mas "App", id: 1' in rendered
    assert parse_bundle_dump(rendered)[0] == declaration


@pytest.mark.parametrize("line", ['brew "x", link: false', 'cask "y", args: { appdir: "/tmp" }',
                                  'brew "z", trusted: true, link: false', 'uv "ruff"'])
def test_unknown_brewfile_options_are_recorded_verbatim(line):
    declaration, _ = parse_bundle_dump(line + "\n")
    assert declaration.extra_lines == [line] and not declaration.formulae and not declaration.casks
    assert line in declaration.render_brewfile()


def test_unrecognized_brewfile_lines_fail_closed():
    with pytest.raises(BrewError):
        parse_bundle_dump("garbage line\n")
    with pytest.raises(ValueError):
        HomebrewDeclaration(extra_lines=['brew "x"\nsystem("boom")'])


def test_declaration_rejects_unsafe_names_and_dangling_flags():
    with pytest.raises(ValueError):
        HomebrewDeclaration(formulae=['jq"; system(1)'])
    with pytest.raises(ValueError):
        HomebrewDeclaration(formulae=["jq"], restart_service=["other"])


def test_upgrade_runs_the_legacy_chain_in_order(tmp_path):
    packages = _packages(tmp_path, formulae=["jq"], casks=["viewer"])
    fake = FakeRunner(strict=True).on(BREW)
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert outcome.status == "changed"
    commands = [argv[1:3] for argv in fake.argvs()]
    assert commands == [["update"], ["bundle", "install"], ["bundle", "cleanup"], ["upgrade"]]
    install, cleanup = fake.argvs()[1], fake.argvs()[2]
    assert install[-1] == "--no-upgrade" and cleanup[3:4] == ["--no-npm"] and cleanup[-1] == "--force"
    assert all(call.capture is False for call in fake.calls)


def test_upgrade_restarts_changed_services_except_externally_restarted_ones(tmp_path):
    prefix = tmp_path / "homebrew"
    for formula, version in (("tailscale", "1.80.0"), ("managed-svc", "8.0.1"), ("unchanged", "1.0.0")):
        cellar = prefix / "Cellar" / formula / version
        cellar.mkdir(parents=True)
        opt = prefix / "opt" / formula
        opt.parent.mkdir(parents=True, exist_ok=True)
        opt.symlink_to(cellar)
    packages = _packages(tmp_path, formulae=["tailscale", "managed-svc", "unchanged"],
                         restart_service=["tailscale", "managed-svc", "unchanged"],
                         externally_restarted=["managed-svc"])

    def upgrade(argv, _):
        for formula, new_ver in (("tailscale", "1.82.0"), ("managed-svc", "8.0.2")):
            new_cellar = prefix / "Cellar" / formula / new_ver
            new_cellar.mkdir(parents=True)
            link = prefix / "opt" / formula
            link.unlink()
            link.symlink_to(new_cellar)
        return result(argv)

    fake = FakeRunner(strict=True).on(BREW, "upgrade", reply=upgrade).on(BREW)
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False,
                                     runner=fake, prefix=prefix)
    assert outcome.status == "changed"
    restarts = [argv for argv in fake.argvs() if argv[1:3] == ["services", "restart"]]
    assert restarts == [[BREW, "services", "restart", "tailscale"]]
    assert any("tailscale (1.80.0 -> 1.82.0)" in action for action in outcome.actions)
    assert not any("managed-svc" in action for action in outcome.actions)
    assert not any("unchanged" in action for action in outcome.actions)



def test_empty_declaration_never_reaches_bundle_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(brew, "detect_self_homebrew_pin", lambda executable=None: (None, None))
    packages = _packages(tmp_path)
    (packages / "homebrew.toml").write_text("formulae = []\n")
    fake = FakeRunner().on(BREW)
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert outcome.status == "failed" and "refusing" in outcome.message
    assert not fake.ran(BREW, "bundle") and not fake.ran(BREW, "upgrade")


def test_a_failed_step_stops_the_chain(tmp_path):
    packages = _packages(tmp_path, formulae=["jq"])
    fake = FakeRunner().on(BREW, "bundle", "install", reply=1).on(BREW)
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert outcome.status == "failed" and not fake.ran(BREW, "upgrade")


def test_dry_run_executes_nothing(tmp_path):
    packages = _packages(tmp_path, formulae=["jq"])
    fake = FakeRunner(strict=True)
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=True, runner=fake)
    assert fake.calls == [] and any("bundle cleanup" in action for action in outcome.actions)


def test_missing_declaration_is_recorded_from_leaf_state(tmp_path, monkeypatch):
    monkeypatch.setattr(brew.shutil, "which", lambda name: "/fake/code" if name == "code" else None)
    packages = _packages(tmp_path)
    fake = (
        FakeRunner()
        .on(BREW, "tap", reply="acme/tools\nhomebrew/core\n")
        .on(BREW, "leaves", reply="jq\nacme/tools/widget\nsvc\n")
        .on(BREW, "list", "--cask", "--full-name", "-1", reply="homebrew/cask/viewer\nacme/tools/tool-app\n")
        .on("/fake/code", "--list-extensions", reply="pub.ext\n")
        .on(BREW)
    )
    outcome = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert outcome.status == "changed" and fake.ran(BREW, "upgrade") and not fake.ran(BREW, "bundle", "cleanup")
    assert not fake.ran(BREW, "bundle", "dump")
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["taps"] == ["acme/tools"]
    assert stored["formulae"] == ["jq", "acme/tools/widget", "svc"]
    assert stored["casks"] == ["viewer", "acme/tools/tool-app"]
    assert stored["vscode"] == ["pub.ext"]


@pytest.mark.parametrize("leaves_reply", [1, ""])
def test_a_bad_leaf_capture_never_replaces_the_declaration(tmp_path, leaves_reply):
    packages = _packages(tmp_path, formulae=["jq"])
    before = (packages / "homebrew.toml").read_bytes()
    fake = (
        FakeRunner()
        .on(BREW, "tap", reply="")
        .on(BREW, "leaves", reply=leaves_reply)
        .on(BREW, "list", "--cask", "--full-name", "-1", reply="")
    )
    ctx = brew.machine_context(make_profile(tmp_path, packages_dir=packages), runner=fake)
    with pytest.raises(BrewError):
        brew.sync_declaration(ctx, BREW)
    assert (packages / "homebrew.toml").read_bytes() == before


def test_leaf_capture_without_extensions_cannot_erase_declared_extensions(tmp_path, monkeypatch):
    monkeypatch.setattr(brew.shutil, "which", lambda name: None)
    packages = _packages(tmp_path, formulae=["jq"], vscode=["pub.ext"])
    fake = (
        FakeRunner()
        .on(BREW, "tap", reply="")
        .on(BREW, "leaves", reply="jq\n")
        .on(BREW, "list", "--cask", "--full-name", "-1", reply="")
    )
    ctx = brew.machine_context(make_profile(tmp_path, packages_dir=packages), runner=fake)
    with pytest.raises(BrewError, match="VS Code"):
        brew.sync_declaration(ctx, BREW)
    assert tomllib.loads((packages / "homebrew.toml").read_text())["vscode"] == ["pub.ext"]


def test_registration_records_only_explicit_leaves_and_never_dumps_transitives(tmp_path):
    packages = _packages(tmp_path, formulae=["jq", "svc"], restart_service=["svc"], vscode=["pub.ext"])
    fake = (
        FakeRunner()
        .on(BREW, "list", "--formula", "--full-name", "-1", reply="jq\nsvc\nnew\ntransitive-lib\n")
        .on(BREW, "list", "--cask", "--full-name", "-1", reply="homebrew/cask/viewer\nacme/tools/custom-app\n")
        .on(BREW)
    )
    profile = make_profile(tmp_path, packages_dir=packages)

    # Install formula leaf: ONLY `new` added (not `transitive-lib`), never runs `brew bundle dump`!
    assert brew.register(profile, "install", ["--quiet", "new"], runner=fake) == 0
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["formulae"] == ["jq", "svc", "new"]
    assert stored["restart_service"] == ["svc"] and stored["vscode"] == ["pub.ext"]
    assert "transitive-lib" not in stored["formulae"]
    assert not fake.ran(BREW, "bundle", "dump")
    assert fake.argvs()[0] == [BREW, "install", "--quiet", "new"]

    # Auto-detect cask without `--cask` flag, stripping `homebrew/cask/` while keeping third-party tap!
    assert brew.register(profile, "install", ["viewer", "--appdir", "/Applications", "custom-app"], runner=fake) == 0
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["casks"] == ["viewer", "acme/tools/custom-app"]
    assert "/Applications" not in stored["formulae"] and "/Applications" not in stored["casks"]

    # Tap with optional custom URL records ONLY `owner/repo`.
    assert brew.register(profile, "tap", ["acme/tools", "https://example.invalid/tap.git"], runner=fake) == 0
    assert tomllib.loads((packages / "homebrew.toml").read_text())["taps"] == ["acme/tools"]

    # Uninstall removes ONLY the requested leaf and cleans up dependent restart_service safely.
    assert brew.register(profile, "uninstall", ["svc", "custom-app"], runner=fake) == 0
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["formulae"] == ["jq", "new"] and stored["restart_service"] == []
    assert stored["casks"] == ["viewer"] and stored["vscode"] == ["pub.ext"]

    # Untap removes the tap cleanly.
    assert brew.register(profile, "untap", ["acme/tools"], runner=fake) == 0
    assert tomllib.loads((packages / "homebrew.toml").read_text())["taps"] == []


def test_failed_brew_operation_does_not_touch_the_declaration(tmp_path):
    packages = _packages(tmp_path, formulae=["jq"])
    before = (packages / "homebrew.toml").read_bytes()
    fake = FakeRunner().on(BREW, "install", reply=result([], returncode=4))
    assert brew.register(make_profile(tmp_path, packages_dir=packages), "install", ["bad"], runner=fake) == 4
    assert (packages / "homebrew.toml").read_bytes() == before
    assert not fake.ran(BREW, "bundle", "dump")


def test_sync_vscode_records_extensions_and_guards_empty_output(tmp_path, monkeypatch):
    monkeypatch.setattr(brew.shutil, "which", lambda name: "/fake/code" if name == "code" else None)
    packages = _packages(tmp_path, formulae=["jq"], vscode=["old.ext"])
    profile = make_profile(tmp_path, packages_dir=packages)
    with pytest.raises(BrewError, match="refusing"):
        brew.sync_vscode(profile, runner=FakeRunner().on("/fake/code", reply=""))
    assert brew.sync_vscode(profile, runner=FakeRunner().on("/fake/code", reply="b.ext\na.ext\nb.ext\n")) == 2
    assert tomllib.loads((packages / "homebrew.toml").read_text())["vscode"] == ["a.ext", "b.ext"]


def _app(path: Path, bundle_id: str = "com.example.app") -> Path:
    (path / "Contents").mkdir(parents=True)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    return path


def test_unquarantine_strips_marked_version_dirs_and_link_targets_only(tmp_path):
    caskroom = tmp_path / "Caskroom"
    version = caskroom / "viewer" / "1.0"
    version.mkdir(parents=True)
    (caskroom / "viewer" / ".metadata").mkdir()
    app = _app(tmp_path / "Applications" / "Viewer.app")
    (version / "Viewer.app").symlink_to(app)
    clean = caskroom / "clean" / "2.0"
    clean.mkdir(parents=True)
    marked = {str(version), str(app / "Contents")}

    def xattr(argv, _):
        if argv[1] == "-dr":
            return result(argv)
        return result(argv, stdout="com.apple.quarantine\n" if argv[1] in marked else "com.apple.provenance\n")

    fake = FakeRunner().on("/usr/bin/xattr", reply=xattr)
    outcome = brew.run_unquarantine_phase(make_profile(tmp_path), dry_run=False, runner=fake, caskroom=caskroom)
    stripped = [argv[-1] for argv in fake.argvs() if argv[1] == "-dr"]
    assert sorted(stripped) == sorted([str(version), str(app)])
    assert all(".metadata" not in argv[-1] for argv in fake.argvs())
    assert outcome.status == "changed"


def test_prune_cask_installers_deletes_only_declared_contained_pkgs(tmp_path):
    caskroom = tmp_path / "Caskroom"
    version = caskroom / "big" / "2026"
    version.mkdir(parents=True)
    (version / "installer.pkg").write_bytes(b"x" * 10)
    (version / "keep.bin").write_bytes(b"binary")
    outside = tmp_path / "outside.pkg"
    outside.write_bytes(b"precious")
    info = {"casks": [
        {"token": "big", "installed": "2026", "artifacts": [{"pkg": ["installer.pkg"]}, {"pkg": [["../../../outside.pkg", {}]]}]},
        {"token": "gone", "installed": None, "artifacts": [{"pkg": ["x.pkg"]}]},
    ]}
    fake = FakeRunner().on(BREW, "info", reply=json.dumps(info))
    outcome = brew.run_prune_installers_phase(make_profile(tmp_path), dry_run=False, runner=fake, caskroom=caskroom)
    assert not (version / "installer.pkg").exists() and (version / "keep.bin").exists() and outside.exists()
    assert outcome.actions == ("delete installer big/2026/installer.pkg",)


def _dbus_plist(home: Path, program: str) -> Path:
    plist = home / "Library" / "LaunchAgents" / "org.freedesktop.dbus-session.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(plistlib.dumps({"ProgramArguments": [program, "--session"]}))
    return plist


def test_stale_dbus_agent_is_removed_only_when_its_daemon_is_gone(tmp_path):
    home = tmp_path / "home"
    plist = _dbus_plist(home, str(tmp_path / "missing" / "dbus-daemon"))
    fake = FakeRunner(strict=True).on(brew.LAUNCHCTL)
    outcome = brew.run_prune_dbus_phase(make_profile(tmp_path), dry_run=False, runner=fake, uid=501)
    assert not plist.exists() and outcome.status == "changed"
    assert fake.argvs() == [[brew.LAUNCHCTL, "bootout", "gui/501/org.freedesktop.dbus-session"],
                            [brew.LAUNCHCTL, "unsetenv", "DBUS_LAUNCHD_SESSION_BUS_SOCKET"]]


def test_installed_dbus_daemon_is_left_alone(tmp_path):
    daemon = tmp_path / "bin" / "dbus-daemon"
    daemon.parent.mkdir()
    daemon.write_text("#!/bin/sh\n")
    os.chmod(daemon, 0o755)
    plist = _dbus_plist(tmp_path / "home", str(daemon))
    fake = FakeRunner(strict=True)
    assert brew.run_prune_dbus_phase(make_profile(tmp_path), dry_run=False, runner=fake).status == "ok"
    assert plist.exists() and fake.calls == []


def test_running_cellar_formulae_are_protected_in_upgrade_and_cleanup(tmp_path, monkeypatch):
    """D-07 / P-32: brew-upgrade and brew-cleanup never upgrade or prune the running mactrl Cellar."""
    cellar_mactrl = tmp_path / "opt" / "homebrew" / "Cellar" / "mactrl" / "0.1.1" / "libexec"
    cellar_py = tmp_path / "opt" / "homebrew" / "Cellar" / "python@3.13" / "3.13.2" / "bin" / "python3.13"
    cellar_mactrl.mkdir(parents=True)
    cellar_py.parent.mkdir(parents=True)
    cellar_py.write_text("#!/bin/sh\n")
    (cellar_mactrl / "bin").mkdir()
    venv_py = cellar_mactrl / "bin" / "python"
    venv_py.symlink_to(cellar_py)
    detected = brew.detect_running_cellar_formulae(paths=[cellar_mactrl, venv_py])
    assert detected == ("mactrl", "python@3.13")

    monkeypatch.setattr(brew, "detect_running_cellar_formulae", lambda paths=None: ("mactrl", "python@3.13"))
    monkeypatch.setattr(brew, "detect_self_homebrew_pin", lambda executable=None: (None, None))
    packages = _packages(tmp_path, formulae=["jq"])
    fake = (
        FakeRunner(strict=True)
        .on(BREW, "outdated", "--formula", "--quiet", reply="mactrl\njq\npython@3.13\n")
        .on(BREW)
    )
    upgrade = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert upgrade.status == "changed"
    assert any("deferred self-upgrade" in w and "mactrl" in w for w in upgrade.warnings)
    assert [BREW, "upgrade"] not in fake.argvs()
    assert [BREW, "upgrade", "--formula", "jq"] in fake.argvs()
    assert [BREW, "upgrade", "--cask"] in fake.argvs()

    clean_fake = FakeRunner(strict=True).on(BREW)
    cleanup = brew.run_cleanup_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=clean_fake)
    assert cleanup.status == "changed"
    assert [BREW, "autoremove"] in clean_fake.argvs()
    assert not clean_fake.ran(BREW, "cleanup")
    assert any("deferred" in w and "mactrl" in w for w in cleanup.warnings)


def test_brew_upgrade_offline_skips_remote_update_and_upgrade(tmp_path):
    """D-13: offline brew-upgrade skips brew update and brew upgrade cleanly."""
    packages = _packages(tmp_path, formulae=["jq"])
    fake = FakeRunner(strict=True)
    outcome = brew.run_upgrade_phase(
        make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake, offline=True
    )
    assert outcome.status == "ok"
    assert fake.calls == []
    assert any("offline mode" in w for w in outcome.warnings)


def test_package_modules_gates_brew_casks_and_taps_symmetrically(tmp_path):
    """D-14: package_modules filters brew taps and casks just like formulae (both brew:<name> and typed prefixes)."""
    base = HomebrewDeclaration(
        taps=["enabled/tap", "disabled/tap"],
        formulae=["jq", "gated-formula"],
        casks=["viewer", "gated-cask"],
    )
    profile = make_profile(
        tmp_path,
        enabled_modules=["core"],
        package_modules={
            "brew:gated-formula": "extra",
            "brew:gated-cask": "extra",
            "brew:disabled/tap": "extra",
        },
    )
    merged = brew.merge_brew_declaration(base, None, profile=profile)
    assert merged.taps == ["enabled/tap"]
    assert merged.formulae == ["jq"]
    assert merged.casks == ["viewer"]
    rendered = merged.render_brewfile()
    assert "disabled/tap" not in rendered
    assert "gated-cask" not in rendered
    assert "gated-formula" not in rendered
    assert 'cask "viewer"' in rendered
    assert 'tap "enabled/tap"' in rendered

    from types import SimpleNamespace

    typed_profile = SimpleNamespace(
        enabled_modules=["core"],
        package_modules={"brew-cask:gated-cask": "extra", "brew-tap:disabled/tap": "extra"},
    )
    merged_typed = brew.merge_brew_declaration(base, None, profile=typed_profile)
    assert merged_typed.taps == ["enabled/tap"]
    assert merged_typed.casks == ["viewer"]
    assert merged_typed.formulae == ["jq", "gated-formula"]


def test_single_uv_python_runtime_not_flagged_as_cellar_but_still_self_pins_mactrl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running mactrl from ~/.local/bin/python3 never falsely flags python@3.13/mactrl Cellar while still self-pinning Homebrew mactrl."""
    uv_py_root = tmp_path / "home" / ".local" / "share" / "uv" / "python" / "cpython-3.15.2-macos-aarch64-none"
    uv_py = uv_py_root / "bin" / "python3.15"
    uv_mod = uv_py_root / "lib" / "python3.15" / "site-packages" / "mpcli" / "brew.py"
    uv_py.parent.mkdir(parents=True)
    uv_mod.parent.mkdir(parents=True)
    uv_py.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_mod.write_text("# stub\n", encoding="utf-8")

    cellar_mactrl = tmp_path / "opt" / "homebrew" / "Cellar" / "mactrl" / "0.2.0"
    (cellar_mactrl / "libexec" / "src").mkdir(parents=True)
    (cellar_mactrl / "INSTALL_RECEIPT.json").write_text(json.dumps({"source": {"tap": "example/mactrl"}}))
    opt_mactrl = tmp_path / "opt" / "homebrew" / "opt" / "mactrl"
    opt_mactrl.parent.mkdir(parents=True, exist_ok=True)
    opt_mactrl.symlink_to(cellar_mactrl)

    monkeypatch.setattr(brew.sys, "prefix", str(uv_py_root))
    monkeypatch.setattr(brew.sys, "executable", str(uv_py))
    monkeypatch.setattr(brew, "__file__", str(uv_mod))
    monkeypatch.setenv("MACTRL_HOMEBREW_SRC", str(opt_mactrl / "libexec" / "src"))
    monkeypatch.delenv("MACTRL_TCC_ANCHOR_BIN", raising=False)
    monkeypatch.setattr(brew.shutil, "which", lambda name, path=None: str(tmp_path / "home" / ".local" / "bin" / "mactrl") if name == "mactrl" else None)

    assert brew.detect_running_cellar_formulae() == ()
    assert brew.detect_self_homebrew_pin() == ("example/mactrl", "example/mactrl/mactrl")

    packages = _packages(tmp_path, formulae=["jq"])
    fake = FakeRunner(strict=True).on(BREW)
    upgrade = brew.run_upgrade_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert upgrade.status == "changed"
    assert [BREW, "upgrade"] in fake.argvs()
    assert not any("deferred self-upgrade" in w for w in upgrade.warnings)

    clean_fake = FakeRunner(strict=True).on(BREW)
    cleanup = brew.run_cleanup_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=clean_fake)
    assert cleanup.status == "changed"
    assert [BREW, "cleanup", "-s", "--prune=all"] in clean_fake.argvs()
    assert not any("deferred" in w for w in cleanup.warnings)



