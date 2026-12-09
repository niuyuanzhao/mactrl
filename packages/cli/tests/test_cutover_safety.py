"""Focused regression tests for P0/P1/P2 cutover safety fixes across mpcli."""

from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import stat
import tomllib

import pytest

from mpcore.launchd import ServiceSpec, render_plist_bytes
from mpcore.process import ProcessResult
from machine_fakes import FakeRunner, make_profile, result
from mpcli import brew, inventory, quarantine, shell
from mpcli.installers import app_installer, hammerspoon, pake
from mpcli.main import run_apply, run_services_phase
from mpcli.manifest import PlatformProfile, load_profile
from mpcli.plugins import PluginLoadSpec, PluginRequiresSpec
from mpcli.toolchains import python as py_toolchain


def _proc_result(argv, *, code=0, stdout=b"", stderr=b""):
    return ProcessResult(
        argv=list(argv),
        returncode=code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        duration_ms=0,
    )


def _make_app(path: Path, bundle_id: str = "org.example.app", marker: str = "v1") -> Path:
    (path / "Contents").mkdir(parents=True, exist_ok=True)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    (path / "Contents" / "marker").write_text(marker)
    return path


# 1. detect_self_homebrew_pin under short PATH when sys.executable resolves to Cellar/python@3.13/...
def test_detect_self_homebrew_pin_uses_sys_prefix_and_file_under_short_path(tmp_path: Path, monkeypatch) -> None:
    cellar_mactrl = tmp_path / "opt" / "homebrew" / "Cellar" / "mactrl" / "0.1.1"
    venv = cellar_mactrl / "libexec"
    (venv / "bin").mkdir(parents=True)
    (cellar_mactrl / "INSTALL_RECEIPT.json").write_text(json.dumps({"source": {"tap": "example/tap"}}))

    cellar_py = tmp_path / "opt" / "homebrew" / "Cellar" / "python@3.13" / "3.13.2" / "bin" / "python3.13"
    cellar_py.parent.mkdir(parents=True)
    cellar_py.write_text("#!/bin/sh\n")
    venv_py = venv / "bin" / "python"
    venv_py.symlink_to(cellar_py)

    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(brew.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(brew.sys, "executable", str(venv_py))
    monkeypatch.setattr(brew.sys, "prefix", str(venv))
    monkeypatch.setattr(brew, "__file__", str(tmp_path / "outside" / "brew.py"))

    assert brew.detect_self_homebrew_pin() == ("example/tap", "example/tap/mactrl")

    # Also succeeds via __file__ alone if sys.prefix is outside Cellar.
    mod_file = venv / "lib" / "python3.13" / "site-packages" / "mpcli" / "brew.py"
    mod_file.parent.mkdir(parents=True)
    mod_file.write_text("# stub\n")
    monkeypatch.setattr(brew.sys, "prefix", str(tmp_path / "other"))
    monkeypatch.setattr(brew, "__file__", str(mod_file))
    assert brew.detect_self_homebrew_pin() == ("example/tap", "example/tap/mactrl")


# 2. externally_restarted preservation in _apply_leaf_mutation and sync_declaration
def test_uninstall_preserves_plugin_owned_externally_restarted(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text(
        'formulae = ["btop", "jq"]\n'
        'externally_restarted = ["cliproxyapi", "btop"]\n'
    )
    plugin_dir = tmp_path / "gateway-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        "schema_version: 1\n"
        "name: gateway\n"
        "requires:\n"
        "  brew_formulae: [cliproxyapi]\n"
        "  brew_restart_service: [cliproxyapi]\n"
    )
    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        enabled_modules=["gateway"],
        plugins=[PluginLoadSpec(source=f"path:{plugin_dir}", module="gateway")],
    )
    fake = FakeRunner().on("/fake/brew")
    assert brew.register(profile, "uninstall", ["btop"], runner=fake) == 0
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["formulae"] == ["jq"]
    assert stored["externally_restarted"] == ["cliproxyapi"]

    # sync_declaration also preserves plugin-owned externally_restarted entries.
    sync_fake = (
        FakeRunner()
        .on("/fake/brew", "tap", reply="")
        .on("/fake/brew", "leaves", reply="jq\ncliproxyapi\n")
        .on("/fake/brew", "list", "--cask", "--full-name", "-1", reply="")
    )
    ctx = brew.machine_context(profile, runner=sync_fake)
    brew.sync_declaration(
        ctx,
        "/fake/brew",
        plugin_requires=PluginRequiresSpec(brew_formulae=["cliproxyapi"]),
    )
    stored_after_sync = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored_after_sync["formulae"] == ["jq"]
    assert stored_after_sync["externally_restarted"] == ["cliproxyapi"]


# 3. uncached-plugin guard in brew-upgrade and python phases
def test_brew_upgrade_and_python_refuse_uncached_active_plugins(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")

    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text('formulae = ["jq"]\n')
    (packages / "python-requirements.txt").write_text("httpx\n")
    (packages / "python-overrides.txt").write_text("")
    (packages / "python-import-checks.txt").write_text("import json\n")

    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(source="github:example/uncached-plugin@main", module="core")],
    )

    brew_fake = FakeRunner(strict=True)
    brew_outcome = brew.run_upgrade_phase(profile, dry_run=False, runner=brew_fake)
    assert brew_outcome.status == "failed"
    assert "uncached-plugin" in brew_outcome.message
    assert "plugins-fetch" in brew_outcome.message
    assert brew_fake.calls == []

    py_fake = FakeRunner(strict=True)
    py_outcome = py_toolchain.run_phase(profile, dry_run=False, runner=py_fake)
    assert py_outcome.status == "failed"
    assert "uncached-plugin" in py_outcome.message
    assert "plugins-fetch" in py_outcome.message
    assert py_fake.calls == []


# 4. link_console_scripts interpreter protection & unlisted uv link preservation
def test_link_console_scripts_never_links_or_removes_interpreters_and_keeps_unlisted_uv_links(tmp_path: Path) -> None:
    uv_root = tmp_path / "uv" / "python"
    old_bin = uv_root / "cpython-3.14.9" / "bin"
    new_bin = uv_root / "cpython-3.15.2" / "bin"
    for directory in (old_bin, new_bin):
        directory.mkdir(parents=True)
        for name in ("python", "python3", "python3.15", "python3-config", "ruff", "unlisted-tool"):
            script = directory / name
            script.write_text("#!/bin/sh\n")
            script.chmod(0o755)

    user_bin = tmp_path / "bin"
    user_bin.mkdir()
    # Pre-existing interpreter symlinks (even if mistakenly listed in previous manifest!)
    for interp in ("python", "python3", "python3.15", "python3-config"):
        (user_bin / interp).symlink_to(old_bin / interp)
    # Pre-existing symlink under uv_root NOT in previous manifest
    (user_bin / "unlisted-tool").symlink_to(old_bin / "unlisted-tool")

    manifest = tmp_path / "state" / "python-console-scripts.txt"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("python\npython3\npython3.15\npython3-config\n")

    linked, removed = py_toolchain.link_console_scripts(
        new_bin, user_bin, manifest, uv_root=uv_root, search_dirs=[]
    )
    assert linked == ["ruff"]
    assert removed == []
    assert manifest.read_text() == "ruff\n"
    for interp in ("python", "python3", "python3.15", "python3-config"):
        assert (user_bin / interp).is_symlink()
        assert os.readlink(user_bin / interp) == str(old_bin / interp)
    assert os.readlink(user_bin / "unlisted-tool") == str(old_bin / "unlisted-tool")
    assert os.readlink(user_bin / "ruff") == str(new_bin / "ruff")


# 5. shell.py legacy MacOSConfigs fences + deduplication + symlink-safe plugin pruning
def test_shell_replaces_legacy_macosconfigs_fences_and_deduplicates_coexisting_blocks(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\n")
    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text("state_dir: /tmp/s\n")

    (home / ".zshrc").write_text(
        "# user zshrc\n"
        "# >>> MacOSConfigs Loader >>>\n"
        "source /legacy/loader.zsh\n"
        "# <<< MacOSConfigs Loader <<<\n"
    )
    (home / ".zshenv").write_text(
        "# user zshenv\n"
        "# >>> MacOSConfigs env >>>\n"
        "export LEGACY=1\n"
        "# <<< MacOSConfigs env <<<\n"
    )

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_file))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    monkeypatch.setattr("mpcli.brew.default_brew_prefix", lambda: Path("/opt/fake-prefix"))

    profile = make_profile(tmp_path, shell_dir=shell_dir)
    outcome = shell.run_zsh_phase(profile, dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "changed"
    zshrc_text = (home / ".zshrc").read_text()
    zshenv_text = (home / ".zshenv").read_text()
    assert "# user zshrc" in zshrc_text
    assert "MacOSConfigs Loader" not in zshrc_text
    assert zshrc_text.count(shell.ZSHRC_BEGIN) == 1
    assert "# user zshenv" in zshenv_text
    assert "MacOSConfigs env" not in zshenv_text
    assert zshenv_text.count(shell.ZSHENV_BEGIN) == 1

    # When both current and legacy fences coexist, legacy fences are stripped cleanly.
    coexisting = (
        "# top\n"
        f"{shell.ZSHRC_BEGIN}\nold-current\n{shell.ZSHRC_END}\n"
        "# middle\n"
        "# >>> MacOSConfigs Loader >>>\nold-legacy\n# <<< MacOSConfigs Loader <<<\n"
        "# >>> macos-platform loader >>>\nold-platform\n# <<< macos-platform loader <<<\n"
        "# bottom\n"
    )
    merged = shell.merge_fenced_block(
        coexisting,
        f"{shell.ZSHRC_BEGIN}\nfresh\n{shell.ZSHRC_END}\n",
        begin=shell.ZSHRC_BEGIN,
        end=shell.ZSHRC_END,
        legacy_fences=shell._LEGACY_ZSHRC_FENCES,
    )
    assert merged.count(shell.ZSHRC_BEGIN) == 1
    assert "fresh" in merged
    assert "MacOSConfigs Loader" not in merged
    assert "macos-platform loader" not in merged
    assert "# top" in merged and "# middle" in merged and "# bottom" in merged


def test_shell_plugins_phase_ignores_symlink_entries_without_deleting_target(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\n")
    monkeypatch.setenv("HOME", str(home))
    profile = make_profile(tmp_path, shell_dir=shell_dir)
    base = shell.plugin_root(shell.machine_context(profile))
    base.mkdir(parents=True)
    outside = tmp_path / "outside-plugin"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe")
    (base / "linked").symlink_to(outside, target_is_directory=True)

    outcome = shell.run_plugins_phase(profile, dry_run=False, runner=FakeRunner(strict=True))
    assert outcome.status == "ok"
    assert (outside / "keep.txt").read_text() == "safe"


# 6. Hammerspoon legacy MacOSConfigs Loader replacement
def test_hammerspoon_replaces_legacy_macosconfigs_loader_stub(tmp_path: Path) -> None:
    home = tmp_path / "home"
    loader = home / ".hammerspoon" / "init.lua"
    loader.parent.mkdir(parents=True)
    legacy_stub = (
        "-- user preamble\n"
        "hs.hotkey.bind({'cmd', 'alt'}, 'R', hs.reload)\n\n"
        "-- MacOSConfigs Loader\n"
        'local cloud_init = os.getenv("HOME") .. "/Documents/MacOSConfigs/hammerspoon/init.lua"\n'
        "if hs.fs.attributes(cloud_init) then\n"
        "    dofile(cloud_init)\n"
        "end\n"
    )
    loader.write_text(legacy_stub, encoding="utf-8")
    init_path = tmp_path / "state" / "hammerspoon" / "init.lua"
    assert hammerspoon.install_loader(home, init_path, dry_run=False) is True
    updated = loader.read_text(encoding="utf-8")
    assert "MacOSConfigs Loader" not in updated
    assert "cloud_init" not in updated
    assert "-- user preamble" in updated
    assert "hs.hotkey.bind({'cmd', 'alt'}, 'R', hs.reload)" in updated
    assert "-- >>> mactrl hammerspoon >>>" in updated
    assert hammerspoon.install_loader(home, init_path, dry_run=False) is False

    # Strictly legacy stub file with no user lines is replaced cleanly.
    pure_legacy = (
        "-- MacOSConfigs Loader\n"
        'local cloud_init = "/legacy/init.lua"\n'
        "if hs.fs.attributes(cloud_init) then\n"
        "    dofile(cloud_init)\n"
        "end\n"
    )
    loader.write_text(pure_legacy, encoding="utf-8")
    assert hammerspoon.install_loader(home, init_path, dry_run=False) is True
    assert loader.read_text(encoding="utf-8") == hammerspoon.render_loader(init_path)


# 7. inventory.py Homebrew 7 --no-installed-on-request + fallback
def test_inventory_falls_back_to_installed_as_dependency_when_no_installed_on_request_fails(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text('formulae = ["jq"]\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: "/b/brew")
    monkeypatch.setattr("mpcli.brew.detect_self_homebrew_pin", lambda executable=None: (None, None))
    monkeypatch.setattr(inventory.shutil, "which", lambda name, path=None: None)
    fake = (
        FakeRunner()
        .on("/b/brew", "list", "--formula", "--installed-on-request", reply="jq\n")
        .on("/b/brew", "list", "--formula", "--no-installed-on-request", reply=result([], returncode=1, stderr="invalid option"))
        .on("/b/brew", "list", "--formula", "--installed-as-dependency", reply="oniguruma\norphan\n")
        .on("/b/brew", "list", "--cask", reply="")
        .on("/b/brew", "tap", reply="")
        .on("/b/brew", "deps", reply="oniguruma\n")
    )
    report = inventory.collect_inventory(make_profile(tmp_path, packages_dir=packages), runner=fake)
    assert report.dependencies["brew/formula"] == {"oniguruma"}
    assert report.pending["brew/formula"] == {"orphan"}
    assert fake.ran("/b/brew", "list", "--formula", "--no-installed-on-request")
    assert fake.ran("/b/brew", "list", "--formula", "--installed-as-dependency")


# 8. retired legacy LaunchAgent & LaunchDaemon cutover support
def test_service_retired_labels_validation() -> None:
    base = {
        "state_dir": "/tmp/state",
        "cache_dir": "/tmp/cache",
        "services": [{"label": "org.example.new", "program_arguments": ["/usr/bin/true"]}],
    }
    valid = PlatformProfile.model_validate({**base, "service_retired_labels": {"org.example.new": ["com.legacy.old"]}})
    assert valid.service_retired_labels == {"org.example.new": ["com.legacy.old"]}

    with pytest.warns(UserWarning, match="org.example.missing"):
        PlatformProfile.model_validate({**base, "service_retired_labels": {"org.example.missing": ["com.legacy.old"]}})
    with pytest.raises(ValueError, match="distinct"):
        PlatformProfile.model_validate({**base, "service_retired_labels": {"org.example.new": ["org.example.new"]}})
    with pytest.raises(ValueError, match="Invalid retired"):
        PlatformProfile.model_validate({**base, "service_retired_labels": {"org.example.new": ["../bad"]}})


def test_services_phase_and_apply_retire_legacy_gui_and_system_services(tmp_path: Path) -> None:
    gui_dir = tmp_path / "agents"
    gui_dir.mkdir()
    sys_dir = tmp_path / "daemons"
    sys_dir.mkdir()
    staging_dir = tmp_path / "staging"

    old_gui_plist = gui_dir / "com.legacy.worker.plist"
    old_gui_plist.write_bytes(render_plist_bytes(ServiceSpec(label="com.legacy.worker", program_arguments=["/usr/bin/true"])))
    old_sys_plist = sys_dir / "com.legacy.daemon.plist"
    old_sys_plist.write_bytes(
        render_plist_bytes(ServiceSpec(label="com.legacy.daemon", program_arguments=["/usr/bin/true"], domain="system"))
    )

    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "host": {"staging_dir": str(staging_dir)},
        "services": [
            {
                "label": "org.example.worker",
                "program_arguments": ["/usr/bin/true"],
                "plist_dir": str(gui_dir),
            },
            {
                "label": "org.example.daemon",
                "program_arguments": ["/usr/bin/true"],
                "domain": "system",
                "plist_dir": str(sys_dir),
            },
        ],
        "service_retired_labels": {
            "org.example.worker": ["com.legacy.worker"],
            "org.example.daemon": ["com.legacy.daemon"],
        },
    }))
    profile = load_profile(profile_path)

    loaded = {"com.legacy.worker": True, "org.example.worker": False, "org.example.daemon": False}
    events: list[tuple[str, str]] = []

    def launchctl_runner(argv, **_kwargs):
        cmd = argv[1]
        target = argv[-1]
        label = target.rsplit("/", 1)[-1].removesuffix(".plist")
        events.append((cmd, label))
        if cmd == "print":
            if loaded.get(label):
                return _proc_result(argv, stdout=b"state = running\npid = 42\n")
            return _proc_result(argv, code=3, stderr=b"Could not find service")
        if cmd == "bootout":
            loaded[label] = False
            return _proc_result(argv)
        if cmd == "bootstrap":
            loaded[label] = True
            return _proc_result(argv)
        return _proc_result(argv)

    # Dry-run reports both gui and system retire actions without mutating disk or booting out.
    dry = run_services_phase(profile, dry_run=True, runner=launchctl_runner)
    assert dry.status == "changed"
    assert "retire gui service com.legacy.worker" in dry.actions
    assert "retire system service com.legacy.daemon" in dry.actions
    assert old_gui_plist.exists() and old_sys_plist.exists()
    assert not any(cmd == "bootout" for cmd, _ in events)

    # Live run retires gui service BEFORE bootstrapping new gui service, and prepends system uninstall BEFORE install.
    events.clear()
    live = run_services_phase(profile, dry_run=False, runner=launchctl_runner)
    assert live.status == "changed"
    assert "retire gui service com.legacy.worker" in live.actions
    assert "add gui service org.example.worker" in live.actions
    assert not old_gui_plist.exists()
    assert (gui_dir / "org.example.worker.plist").is_file()
    bootout_idx = events.index(("bootout", "com.legacy.worker"))
    bootstrap_idx = events.index(("bootstrap", "org.example.worker"))
    assert bootout_idx < bootstrap_idx

    runbook = live.details.get("privileged_runbook", "")
    assert "system/com.legacy.daemon" in runbook
    assert "system/org.example.daemon" in runbook
    assert runbook.index("system/com.legacy.daemon") < runbook.index("org.example.daemon.plist")

    # Also verify run_apply retires legacy gui labels when run directly.
    old_gui_plist.write_bytes(render_plist_bytes(ServiceSpec(label="com.legacy.worker", program_arguments=["/usr/bin/true"])))
    loaded["com.legacy.worker"] = True
    apply_res = run_apply(profile_path, dry_run=False, runner=lambda argv: launchctl_runner(argv))
    assert not old_gui_plist.exists()
    gui_report = next(r for r in apply_res["reports"] if r["applied"])
    assert {"id": "com.legacy.worker", "op": "retire"} in gui_report["applied"]


# 10. P2 symlink safety hardening tests
def test_pake_unlinks_symlink_leftovers_and_uses_atomic_swap(tmp_path: Path) -> None:
    apps_dir = tmp_path / "Applications"
    work_root = tmp_path / "work"
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (outside / "important.txt").write_text("keep")

    app_work = work_root / "Docs"
    app_work.mkdir(parents=True)
    (app_work / "stale.app").symlink_to(outside, target_is_directory=True)
    _make_app(apps_dir / "Docs.app", "com.pake.docs", marker="v1")

    def failing_ditto_runner(argv, cwd=None, env=None, capture=True, timeout=None):
        if argv[0] == "/fake/pake":
            _make_app(Path(cwd) / "out" / "Docs.app", "com.pake.docs", marker="v2")
            return _proc_result(argv)
        if argv[0] == "/usr/bin/ditto":
            return _proc_result(argv, code=1, stderr=b"copy failed")
        return _proc_result(argv)

    builder = pake.PakeBuilder(
        apps_dir=apps_dir,
        state_dir=tmp_path / "state",
        work_root=work_root,
        pake="/fake/pake",
        runner=failing_ditto_runner,
    )
    outcome = builder.build(pake.PakeApp("Docs", "http://127.0.0.1/"), "sig2")
    assert outcome.status == "failed"
    # Symlink leftover was unlinked, NOT followed with rmtree.
    assert (outside / "important.txt").read_text() == "keep"
    assert not (app_work / "stale.app").is_symlink()
    # Atomic swap_in kept the existing v1 app intact when ditto failed!
    assert (apps_dir / "Docs.app" / "Contents" / "marker").read_text() == "v1"


def test_app_installer_handles_unreadable_subdir_and_symlink_prune(tmp_path: Path) -> None:
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    outside = tmp_path / "outside-real-app"
    _make_app(outside, "org.example.real")
    symlink_app = tmp_path / "Applications" / "Linked.app"
    symlink_app.parent.mkdir(parents=True)
    symlink_app.symlink_to(outside, target_is_directory=True)
    (receipts / "linked.json").write_text(
        json.dumps({"path": str(symlink_app), "version": "1", "bundle_id": "org.example.real"})
    )

    installer = app_installer.AppBundleInstaller(receipts, runner=lambda argv: _proc_result(argv))
    removed, warnings = installer.prune([])
    assert removed == [str(symlink_app)]
    assert not symlink_app.is_symlink()
    assert (outside / "Contents" / "Info.plist").is_file()
    assert any("symlink" in w for w in warnings)

    # _removable_without_sudo returns False when a subdirectory cannot be listed by os.walk.
    locked_app = _make_app(tmp_path / "Applications" / "Locked.app", "org.example.locked")
    secret_dir = locked_app / "Contents" / "Secret"
    secret_dir.mkdir()
    secret_dir.chmod(0)
    try:
        assert installer._removable_without_sudo(locked_app) is False
    finally:
        secret_dir.chmod(stat.S_IRWXU)


def test_quarantine_targets_skip_symlink_cask_and_version_dirs(tmp_path: Path) -> None:
    caskroom = tmp_path / "Caskroom"
    outside = tmp_path / "outside-cask"
    (outside / "1.0").mkdir(parents=True)
    real_ver = caskroom / "real-cask" / "2.0"
    real_ver.mkdir(parents=True)
    (caskroom / "linked-cask").symlink_to(outside, target_is_directory=True)
    (caskroom / "real-cask" / "linked-ver").symlink_to(outside / "1.0", target_is_directory=True)

    targets = quarantine.cask_quarantine_targets(caskroom)
    assert targets == [real_ver]


# 11. Declarative retired console-script symlink takeover
def test_console_script_retired_roots_validation_and_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "console_script_retired_roots": [
            "~/Documents/LegacyA",
            "{home}/Documents/LegacyB",
            "/opt/legacy/root",
        ],
    }))
    loaded = load_profile(profile_path)
    assert loaded.console_script_retired_roots == [
        str(home / "Documents" / "LegacyA"),
        str(home / "Documents" / "LegacyB"),
        "/opt/legacy/root",
    ]

    base = {"state_dir": "/tmp/state", "cache_dir": "/tmp/cache"}
    with pytest.raises(ValueError, match="Retired console-script root"):
        PlatformProfile.model_validate({**base, "console_script_retired_roots": ["relative/path"]})
    with pytest.raises(ValueError, match="Retired console-script root"):
        PlatformProfile.model_validate({**base, "console_script_retired_roots": [""]})
    with pytest.raises(ValueError, match="Retired console-script root"):
        PlatformProfile.model_validate({**base, "console_script_retired_roots": ["/tmp/bad\0root"]})


def test_link_console_scripts_takes_over_retired_root_symlinks_only(tmp_path: Path) -> None:
    uv_root = tmp_path / "uv" / "python"
    managed_bin = uv_root / "cpython-3.15.2" / "bin"
    managed_bin.mkdir(parents=True)
    names = ("canvas-api", "canvas-mcp", "regular-tool", "foreign-link", "shadowed-tool", "python3", "python3.15")
    for name in names:
        script = managed_bin / name
        script.write_text("#!/bin/sh\n")
        script.chmod(0o755)

    legacy_root = tmp_path / "legacy" / "MacOSConfigs"
    (legacy_root / "canvas").mkdir(parents=True)
    (legacy_root / "bin").mkdir(parents=True)
    outside_root = tmp_path / "thirdparty"
    outside_root.mkdir(parents=True)
    shadow_dir = tmp_path / "shadow"
    shadow_dir.mkdir(parents=True)
    (shadow_dir / "shadowed-tool").write_text("#!/bin/sh\n")
    (shadow_dir / "shadowed-tool").chmod(0o755)

    user_bin = tmp_path / "home" / ".local" / "bin"
    user_bin.mkdir(parents=True)

    # Absolute symlink under retired root (target does not even need to exist)
    legacy_canvas = legacy_root / "canvas" / "canvas-api"
    (user_bin / "canvas-api").symlink_to(legacy_canvas)
    # Relative symlink resolving under retired root
    rel_target = os.path.relpath(legacy_root / "bin" / "canvas-mcp", user_bin)
    (user_bin / "canvas-mcp").symlink_to(rel_target)
    # Regular file under the same name -> never touched
    (user_bin / "regular-tool").write_text("#!/bin/sh\necho user\n")
    # Symlink outside retired roots -> never touched
    foreign_target = outside_root / "foreign-link"
    (user_bin / "foreign-link").symlink_to(foreign_target)
    # Symlink under retired root, but shadowed elsewhere on PATH -> never touched
    shadowed_legacy = legacy_root / "bin" / "shadowed-tool"
    (user_bin / "shadowed-tool").symlink_to(shadowed_legacy)
    # Interpreter symlinks pointing under retired root -> never touched
    legacy_py3 = legacy_root / "bin" / "python3"
    legacy_py315 = legacy_root / "bin" / "python3.15"
    (user_bin / "python3").symlink_to(legacy_py3)
    (user_bin / "python3.15").symlink_to(legacy_py315)

    manifest = tmp_path / "state" / "python-console-scripts.txt"
    manifest.parent.mkdir(parents=True)

    # Dry-run reports takeovers in linked, writes nothing to user_bin or manifest.
    dry_linked, dry_removed = py_toolchain.link_console_scripts(
        managed_bin,
        user_bin,
        manifest,
        uv_root=uv_root,
        search_dirs=[shadow_dir],
        dry_run=True,
        retired_roots=[legacy_root],
    )
    assert dry_linked == ["canvas-api", "canvas-mcp"]
    assert dry_removed == []
    assert os.readlink(user_bin / "canvas-api") == str(legacy_canvas)
    assert os.readlink(user_bin / "canvas-mcp") == rel_target
    assert not manifest.exists()

    # Live run takes over retired symlinks, records them in manifest, preserves everything else.
    linked, removed = py_toolchain.link_console_scripts(
        managed_bin,
        user_bin,
        manifest,
        uv_root=uv_root,
        search_dirs=[shadow_dir],
        dry_run=False,
        retired_roots=[legacy_root],
    )
    assert linked == ["canvas-api", "canvas-mcp"]
    assert removed == []
    assert os.readlink(user_bin / "canvas-api") == str(managed_bin / "canvas-api")
    assert os.readlink(user_bin / "canvas-mcp") == str(managed_bin / "canvas-mcp")
    assert manifest.read_text() == "canvas-api\ncanvas-mcp\n"
    assert not (user_bin / "regular-tool").is_symlink()
    assert (user_bin / "regular-tool").read_text() == "#!/bin/sh\necho user\n"
    assert os.readlink(user_bin / "foreign-link") == str(foreign_target)
    assert os.readlink(user_bin / "shadowed-tool") == str(shadowed_legacy)
    assert os.readlink(user_bin / "python3") == str(legacy_py3)
    assert os.readlink(user_bin / "python3.15") == str(legacy_py315)


def test_python_phase_dry_run_and_live_report_retired_console_script_takeovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: "/fake/uv" if name == "uv" else None)
    monkeypatch.setattr("mpcli.toolchains.python.find_tool", lambda ctx, name, *extra: "/fake/uv" if name == "uv" else None)

    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "python-requirements.txt").write_text("canvas-cli\n")
    (packages / "python-overrides.txt").write_text("pydantic>=2\n")
    (packages / "python-import-checks.txt").write_text("import json\n")

    uv_py_dir = home / ".local" / "share" / "uv" / "python"
    managed_bin = uv_py_dir / "cpython-3.15.2-macos-aarch64-none" / "bin"
    managed_bin.mkdir(parents=True)
    target = managed_bin / "python3.15"
    for name in ("python3.15", "canvas-api", "kb-mcp-server"):
        exe = managed_bin / name
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)

    legacy_root = home / "Documents" / "MacOSConfigs"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    (user_bin / "canvas-api").symlink_to(legacy_root / "canvas" / "canvas-api")
    (user_bin / "kb-mcp-server").symlink_to(legacy_root / "kb" / "kb-mcp-server")
    # Regular file must stay untouched and must not be reported as a takeover.
    (managed_bin / "custom-user").write_text("#!/bin/sh\n")
    (managed_bin / "custom-user").chmod(0o755)
    (user_bin / "custom-user").write_text("#!/bin/sh\n")

    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        console_script_retired_roots=["{home}/Documents/MacOSConfigs"],
    )
    uv_list = "cpython-3.15.2-macos-aarch64-none <download available>\n"
    fake = (
        FakeRunner()
        .on("/fake/uv", "python", "list", reply=uv_list)
        .on("/fake/uv", "python", "find", reply=f"{target}\n")
        .on(str(target), reply=0)
        .on("/fake/uv", reply=0)
    )

    dry = py_toolchain.run_phase(profile, dry_run=True, runner=fake)
    assert dry.status == "changed"
    assert "relink canvas-api (retired legacy link)" in dry.actions
    assert "relink kb-mcp-server (retired legacy link)" in dry.actions
    assert not any("custom-user" in action for action in dry.actions)
    assert os.readlink(user_bin / "canvas-api") == str(legacy_root / "canvas" / "canvas-api")
    assert os.readlink(user_bin / "kb-mcp-server") == str(legacy_root / "kb" / "kb-mcp-server")

    live = py_toolchain.run_phase(profile, dry_run=False, runner=fake)
    assert live.status == "changed", live.message
    assert "relink canvas-api (retired legacy link)" in live.actions
    assert "relink kb-mcp-server (retired legacy link)" in live.actions
    assert os.readlink(user_bin / "canvas-api") == str(managed_bin / "canvas-api")
    assert os.readlink(user_bin / "kb-mcp-server") == str(managed_bin / "kb-mcp-server")
    assert not (user_bin / "custom-user").is_symlink()
    manifest = tmp_path / "state" / "machine" / py_toolchain.CONSOLE_MANIFEST
    assert manifest.read_text().splitlines() == ["canvas-api", "kb-mcp-server"]



def test_legacy_bin_dir_on_path_under_retired_root_never_shadows_owned_links(tmp_path: Path) -> None:
    # A cutover run from a legacy shell has the retired checkout's bin/ first on PATH. Owned links such
    # as claude-select must neither be skipped as "shadowed" nor pruned, or the command vanishes once the
    # new ~/.zshenv drops the legacy bin/ from PATH.
    uv_root = tmp_path / "uv" / "python"
    managed_bin = uv_root / "cpython-3.15.2" / "bin"
    managed_bin.mkdir(parents=True)
    for name in ("claude-select", "gemini"):
        (managed_bin / name).write_text("#!/bin/sh\n")
        (managed_bin / name).chmod(0o755)
    legacy_bin = tmp_path / "legacy" / "MacOSConfigs" / "bin"
    legacy_bin.mkdir(parents=True)
    (legacy_bin / "claude-select").write_text("#!/bin/sh\n")
    (legacy_bin / "claude-select").chmod(0o755)
    other_bin = tmp_path / "other"
    other_bin.mkdir()
    (other_bin / "gemini").write_text("#!/bin/sh\n")
    (other_bin / "gemini").chmod(0o755)
    user_bin = tmp_path / "home" / ".local" / "bin"
    user_bin.mkdir(parents=True)
    for name in ("claude-select", "gemini"):
        (user_bin / name).symlink_to(managed_bin / name)
    manifest = tmp_path / "state" / py_toolchain.CONSOLE_MANIFEST
    manifest.parent.mkdir(parents=True)
    manifest.write_text("claude-select\ngemini\n")

    linked, removed = py_toolchain.link_console_scripts(
        managed_bin, user_bin, manifest, uv_root=uv_root,
        search_dirs=[legacy_bin, other_bin], retired_roots=[tmp_path / "legacy" / "MacOSConfigs"],
    )

    assert "claude-select" in linked and "claude-select" not in removed
    assert os.readlink(user_bin / "claude-select") == str(managed_bin / "claude-select")
    # A dir outside retired roots still shadows exactly as before (gemini is genuinely provided elsewhere).
    assert "gemini" not in linked and "gemini" in removed
    assert manifest.read_text().splitlines() == ["claude-select"]


def test_external_phase_dry_run_redirects_or_skips_retired_legacy_symlink(tmp_path: Path, monkeypatch) -> None:
    from mpcli.plugins import ExternalPhaseSpec, run_external_phase

    home = tmp_path / "home"
    user_bin = home / ".local" / "bin"
    user_bin.mkdir(parents=True)
    legacy_dir = home / "Documents" / "LegacyCheckout" / "canvas"
    legacy_dir.mkdir(parents=True)
    legacy_script = legacy_dir / "canvas-api"
    legacy_script.write_text("#!/bin/sh\nexit 2\n")
    legacy_script.chmod(0o755)
    (user_bin / "canvas-api").symlink_to(legacy_script)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(user_bin))

    profile = make_profile(
        tmp_path,
        console_script_retired_roots=["{home}/Documents/LegacyCheckout"],
    )
    phase = ExternalPhaseSpec(
        name="canvas",
        argv=["canvas-api", "sync", "--no-mcp"],
        when_installed="canvas-api",
        dry_run_args=["--dry-run"],
        json_args=["--json"],
    )

    # Case 1: managed uv binary does not exist yet -> skip cleanly without invoking retired legacy link.
    strict = FakeRunner(strict=True)
    skipped = run_external_phase(phase, profile, dry_run=True, runner=strict)
    assert skipped.status == "skipped"
    assert skipped.exit_code == 0
    assert "awaiting python phase takeover" in skipped.message
    assert strict.calls == []

    # Case 2: managed uv binary exists -> dry-run redirects directly to managed uv bin/canvas-api.
    managed_bin = home / ".local" / "share" / "uv" / "python" / "cpython-3.15.2-macos-aarch64-none" / "bin"
    managed_bin.mkdir(parents=True)
    managed_script = managed_bin / "canvas-api"
    managed_script.write_text("#!/bin/sh\nexit 0\n")
    managed_script.chmod(0o755)

    seen_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def runner(argv, *, env=None, capture=True, timeout=None, cwd=None):
        seen_calls.append((list(argv), dict(env) if env else None))
        return _proc_result(argv, stdout=json.dumps({"status": "ok", "actions": ["checked"]}).encode())

    redirected = run_external_phase(phase, profile, dry_run=True, runner=runner)
    assert redirected.status == "ok"
    assert len(seen_calls) == 1
    called_argv, called_env = seen_calls[0]
    assert called_argv == [str(managed_script), "sync", "--no-mcp", "--dry-run", "--json"]
    assert called_env is not None and called_env["PATH"].startswith(str(managed_bin) + os.pathsep)


def test_services_phase_and_apply_block_replacement_when_retired_legacy_is_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-36: run_services_phase and run_apply must not bootstrap replacement if retired legacy is deferred."""
    from mpcore import launchd as core_launchd
    from mpcore import process as core_process

    agents = tmp_path / "agents"
    agents.mkdir()
    anchor = "/Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    legacy_spec = ServiceSpec(
        label="com.local.workspace",
        program_arguments=[anchor, "--", "/usr/bin/true"],
        plist_dir=str(agents),
    )
    (agents / "com.local.workspace.plist").write_bytes(render_plist_bytes(legacy_spec))

    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "host": {"anchor": {"app_path": "/Applications/Workspace Host.app", "executable_name": "workspace-host"}},
        "services": [{
            "label": "org.macos-platform.workspace",
            "program_arguments": [anchor, "--", "/usr/bin/true"],
            "plist_dir": str(agents),
        }],
        "service_retired_labels": {"org.macos-platform.workspace": ["com.local.workspace"]},
    }))
    profile = load_profile(profile_path)
    monkeypatch.setattr(core_process, "responsible_pid", lambda pid: 700 if pid == 999 else 1)
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 700 if pid == 999 else 1)
    from mphost import anchors as host_anchors
    monkeypatch.setattr(
        "mpcli.manifest.count_dependents_probe",
        lambda runner=None: host_anchors.count_dependents_probe(
            runner if runner is not None else core_process.run_argv,
            lambda pid: 700 if pid == 999 else 1,
        ),
    )

    events: list[list[str]] = []

    def runner(argv, **_kw):
        events.append(list(argv))
        if argv[0] == "/bin/ps":
            return _proc_result(argv, stdout=b" 700 1 workspace-host\n 999 1 tmux\n")
        if argv[:2] == ["/bin/launchctl", "print"] and argv[2].endswith("/com.local.workspace"):
            return _proc_result(argv, stdout=b"state = running\npid = 700\n")
        return _proc_result(argv, code=3, stderr=b"Could not find service")

    phase_res = run_services_phase(profile, dry_run=False, runner=runner)
    assert phase_res.status == "failed" and phase_res.exit_code == 1
    assert "com.local.workspace" in phase_res.message
    assert not any(cmd[:2] == ["/bin/launchctl", "bootstrap"] for cmd in events)
    assert not (agents / "org.macos-platform.workspace.plist").exists()

    events.clear()
    apply_res = run_apply(profile_path, dry_run=False, runner=lambda argv: runner(argv))
    assert apply_res["ok"] is False
    assert not any(cmd[:2] == ["/bin/launchctl", "bootstrap"] for cmd in events)
    assert not (agents / "org.macos-platform.workspace.plist").exists()


def test_system_runbook_refuses_to_retire_vpnbox_when_staged_daemon_is_missing(tmp_path: Path) -> None:
    """D-37: _system_runbook must not emit bootout com.local.vpnbox + bootstrap when daemon.py is absent."""
    sys_dir = tmp_path / "daemons"
    sys_dir.mkdir()
    (sys_dir / "com.local.vpnbox.plist").write_bytes(
        render_plist_bytes(ServiceSpec(label="com.local.vpnbox", program_arguments=["/usr/bin/true"], domain="system"))
    )
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "host": {"staging_dir": str(tmp_path / "staging")},
        "services": [{
            "label": "org.macos-platform.vpnbox",
            "domain": "system",
            "program_arguments": [
                "/usr/bin/python3",
                "/usr/local/libexec/macos-platform/vpnbox/definitely-missing-daemon.py",
                "/usr/local/libexec/macos-platform/vpnbox/profiles.conf",
            ],
            "plist_dir": str(sys_dir),
        }],
        "service_retired_labels": {"org.macos-platform.vpnbox": ["com.local.vpnbox"]},
    }))
    profile = load_profile(profile_path)
    res = run_services_phase(
        profile,
        dry_run=False,
        runner=lambda argv, **_kw: _proc_result(argv, code=3, stderr=b"Could not find service"),
    )
    runbook = res.details.get("privileged_runbook", "")
    assert "com.local.vpnbox" not in runbook
    assert "org.macos-platform.vpnbox" not in runbook
    assert any("vpnbox install" in w for w in res.warnings)


def test_services_phase_prunes_disabled_previously_managed_label_and_keeps_unmanaged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-16: disabling a previously mactrl-managed service prunes only that label, never unmanaged labels."""
    from mpcore import launchd as core_launchd
    from mpcore import process as core_process

    agents = tmp_path / "agents"
    agents.mkdir()
    unmanaged_plist = agents / "com.thirdparty.keepme.plist"
    unmanaged_plist.write_bytes(
        render_plist_bytes(ServiceSpec(label="com.thirdparty.keepme", program_arguments=["/usr/bin/true"]))
    )

    profile_path = tmp_path / "profile.json"
    base_doc = {
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "enabled_modules": ["core", "optional"],
        "service_modules": {"org.example.opt": "optional"},
        "services": [
            {"label": "org.example.core", "program_arguments": ["/usr/bin/true"], "plist_dir": str(agents)},
            {"label": "org.example.opt", "program_arguments": ["/usr/bin/true"], "plist_dir": str(agents)},
        ],
    }
    profile_path.write_text(json.dumps(base_doc))
    loaded = {"org.example.core": False, "org.example.opt": False, "com.thirdparty.keepme": True}

    def runner(argv, **_kw):
        cmd = argv[1]
        label = argv[-1].rsplit("/", 1)[-1].removesuffix(".plist")
        if cmd == "print":
            return _proc_result(argv, stdout=b"state = running\npid = 42\n") if loaded.get(label) else _proc_result(argv, code=3, stderr=b"Could not find service")
        if cmd == "bootstrap":
            loaded[label] = True
            return _proc_result(argv)
        if cmd == "bootout":
            loaded[label] = False
            return _proc_result(argv)
        return _proc_result(argv)

    monkeypatch.setattr(core_process, "responsible_pid", lambda pid: 1)
    monkeypatch.setattr(core_launchd, "responsible_pid", lambda pid: 1)

    first = run_services_phase(load_profile(profile_path), dry_run=False, runner=runner)
    assert first.status == "changed"
    assert (agents / "org.example.opt.plist").is_file()
    assert (tmp_path / "state" / "managed-services.json").is_file()

    # Disable module `optional` -> org.example.opt is pruned; org.example.core and unmanaged third-party stay.
    base_doc["enabled_modules"] = ["core"]
    profile_path.write_text(json.dumps(base_doc))
    second = run_services_phase(load_profile(profile_path), dry_run=False, runner=runner)
    assert second.status == "changed"
    assert "prune gui service org.example.opt" in second.actions
    assert not (agents / "org.example.opt.plist").exists()
    assert loaded["org.example.opt"] is False
    assert (agents / "org.example.core.plist").is_file()
    assert unmanaged_plist.is_file() and loaded["com.thirdparty.keepme"] is True


def test_migrate_legacy_hosts_and_wal_sqlite_backup_with_live_writer_guard(tmp_path: Path, monkeypatch) -> None:
    """S-15 & D-31: migrate workspace/hosts.yaml and WAL-mode SQLite DBs consistently while guarding active writers."""
    import sqlite3
    from mpcli import migrate

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    legacy_repo = tmp_path / "legacy-repo"
    (legacy_repo / "workspace").mkdir(parents=True)
    (legacy_repo / "workspace" / "hosts.yaml").write_text(
        "hosts:\n- alias: local\n  label: Mac\n- alias: lab-server\n  label: Server\n",
        encoding="utf-8",
    )

    legacy_ws = tmp_path / "legacy-ws"
    (legacy_ws / "kb").mkdir(parents=True)
    db_path = legacy_ws / "tr.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items (val) VALUES ('from-wal-1'), ('from-wal-2')")
    conn.commit()
    # Keep a live WAL file with uncommitted checkpoint so raw copy of tr.db alone would lose rows.
    wal_path = Path(f"{db_path}-wal")
    assert wal_path.is_file() and wal_path.stat().st_size > 0
    (legacy_ws / "exits.jsonl").write_text('{"code":0}\n', encoding="utf-8")

    profile = make_profile(tmp_path)

    # Active recent WAL blocks migration unless allow_live=True.
    blocked = migrate.migrate_legacy_state(
        profile, dry_run=False, legacy_repo=legacy_repo, legacy_workspace_dir=legacy_ws,
    )
    assert blocked.status == "failed" and blocked.exit_code == 1
    assert "tr.db-wal" in blocked.message

    # With allow_live=True (or aged WAL + stopped legacy), sqlite3.backup transfers all WAL rows cleanly.
    ok = migrate.migrate_legacy_state(
        profile, dry_run=False, legacy_repo=legacy_repo, legacy_workspace_dir=legacy_ws, allow_live=True,
    )
    conn.close()
    assert ok.status == "changed", ok.message
    migrated_hosts = tmp_path / "state" / "workspace" / "hosts.yaml"
    assert migrated_hosts.is_file() and "lab-server" in migrated_hosts.read_text(encoding="utf-8")
    migrated_db = tmp_path / "state" / "workspace" / "tr.db"
    assert migrated_db.is_file()
    check_conn = sqlite3.connect(str(migrated_db))
    try:
        rows = [r[0] for r in check_conn.execute("SELECT val FROM items ORDER BY id").fetchall()]
    finally:
        check_conn.close()
    assert rows == ["from-wal-1", "from-wal-2"]
    assert (tmp_path / "state" / "workspace" / "exits.jsonl").read_text(encoding="utf-8") == '{"code":0}\n'

    # Non-destructive: existing hosts.yaml is never clobbered.
    migrated_hosts.write_text("hosts:\n- alias: custom\n", encoding="utf-8")
    assert migrate.import_workspace_hosts(legacy_repo, tmp_path / "state", dry_run=False) == []
    assert "custom" in migrated_hosts.read_text(encoding="utf-8")

