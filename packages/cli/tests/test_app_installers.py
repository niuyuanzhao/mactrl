"""App-bundle transaction, release resolvers, Pake builder, TeX Live fonts, and Hammerspoon tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess

import pytest

from mpcore.process import ProcessResult
from mpcli.installers import app_installer, apps, hammerspoon, mactex, pake
from mpcli.installers.app_installer import (
    AppBundleInstaller, AppTarget, InstallError, ReleaseAsset, github_latest_asset, sourceforge_latest_asset,
)
from mpcli.manifest import PlatformProfile


def _result(argv, code=0, stdout=b""):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0)


def _make_app(path: Path, bundle_id: str = "org.example.viewer", marker: str = "v1") -> Path:
    (path / "Contents").mkdir(parents=True)
    (path / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id}))
    (path / "Contents" / "marker").write_text(marker)
    return path


class FakeFetcher:
    def __init__(self, documents=None, payload=b"zip-bytes"):
        self.documents = documents or {}
        self.payload = payload
        self.downloads = []

    def text(self, url, headers=None):
        return self.documents[url]

    def download(self, url, destination):
        self.downloads.append(url)
        destination.write_bytes(self.payload)


class FakeTools:
    """Emulate ditto and xattr; `ditto -x -k` unpacks a new app named Viewer.app."""

    def __init__(self, marker="v2"):
        self.marker = marker
        self.calls = []

    def __call__(self, argv, **_):
        self.calls.append(list(argv))
        if argv[0] == "/usr/bin/ditto" and argv[1:3] == ["-x", "-k"]:
            _make_app(Path(argv[4]) / "pkg" / "Viewer.app", marker=self.marker)
        elif argv[0] == "/usr/bin/ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)


def test_github_resolver_picks_the_arch_asset_and_its_digest():
    payload = {"tag_name": "v4.9", "assets": [
        {"name": "app-osx.zip", "browser_download_url": "https://dl/x86", "digest": "sha256:AA"},
        {"name": "app-osx-m1.zip", "browser_download_url": "https://dl/arm", "digest": "sha256:BB"}]}
    fetcher = FakeFetcher({"https://api.github.com/repos/o/r/releases/latest": json.dumps(payload)})
    asset = github_latest_asset("o/r", r".*osx-m1\.zip$", fetcher)
    assert asset == ReleaseAsset("v4.9", "https://dl/arm", "app-osx-m1.zip", ("sha256", "bb"))
    with pytest.raises(InstallError):
        github_latest_asset("o/r", r"nothing", fetcher)


def test_sourceforge_resolver_reads_md5_and_ignores_entities():
    rss = """<?xml version="1.0"?><rss xmlns:media="http://video.search.yahoo.com/mrss/"><channel>
      <item><title>/pebl/docs.pdf</title><link>https://sf/docs</link></item>
      <item><title>/pebl/2.3/PEBL-2.3.dmg</title><link>https://sf/dmg</link>
        <media:content><media:hash algo="md5">ABCDEF</media:hash></media:content></item>
    </channel></rss>"""
    fetcher = FakeFetcher({"https://sourceforge.net/projects/pebl/rss?path=/pebl": rss})
    asset = sourceforge_latest_asset("pebl", "/pebl", r".*\.dmg$", fetcher)
    assert (asset.version, asset.url, asset.digest) == ("PEBL-2.3.dmg", "https://sf/dmg", ("md5", "abcdef"))


def _installer(tmp_path, fetcher, tools):
    return AppBundleInstaller(tmp_path / "receipts", fetcher=fetcher, runner=tools, staging_root=tmp_path / "stage")


def test_install_swaps_in_the_new_app_and_records_a_receipt(tmp_path):
    target = AppTarget("viewer", tmp_path / "Applications" / "Viewer.app", "zip")
    _make_app(target.path, marker="v1")
    payload = b"zip-bytes"
    asset = ReleaseAsset("v2", "https://dl/v2", "v2.zip", ("sha256", hashlib.sha256(payload).hexdigest()))
    tools = FakeTools()
    installer = _installer(tmp_path, FakeFetcher(payload=payload), tools)
    outcome = installer.install(target, asset)
    assert outcome.status == "installed" and (target.path / "Contents" / "marker").read_text() == "v2"
    receipt = installer.receipt("viewer")
    assert (receipt.version, receipt.bundle_id) == ("v2", "org.example.viewer")
    assert not any(p.name.startswith(".Viewer.app.mp-") for p in target.path.parent.iterdir())
    again = installer.install(target, asset)
    assert again.status == "current" and len(installer.fetcher.downloads) == 1


def test_digest_mismatch_leaves_the_installed_app_untouched(tmp_path):
    target = AppTarget("viewer", tmp_path / "Applications" / "Viewer.app", "zip")
    _make_app(target.path, marker="v1")
    installer = _installer(tmp_path, FakeFetcher(), FakeTools())
    with pytest.raises(InstallError, match="mismatch"):
        installer.install(target, ReleaseAsset("v2", "https://dl", "v2.zip", ("md5", "0" * 32)))
    assert (target.path / "Contents" / "marker").read_text() == "v1" and installer.receipt("viewer") is None


def test_failed_rename_restores_the_previous_app(tmp_path, monkeypatch):
    target = AppTarget("viewer", tmp_path / "Applications" / "Viewer.app", "zip")
    _make_app(target.path, marker="v1")
    real_rename = os.rename
    calls = []

    def flaky(source, destination):
        calls.append(Path(destination).name)
        if Path(source).name.endswith(".mp-staging"):
            raise OSError("disk full")
        return real_rename(source, destination)

    monkeypatch.setattr(app_installer.os, "rename", flaky)
    with pytest.raises(InstallError, match="restored"):
        _installer(tmp_path, FakeFetcher(), FakeTools()).install(target, ReleaseAsset("v2", "u", "v2.zip"))
    assert (target.path / "Contents" / "marker").read_text() == "v1"


def test_prune_removes_only_receipt_owned_apps_with_matching_bundle_ids(tmp_path):
    installer = _installer(tmp_path, FakeFetcher(), FakeTools())
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    owned = _make_app(tmp_path / "Applications" / "Owned.app", "org.example.owned")
    swapped = _make_app(tmp_path / "Applications" / "Swapped.app", "org.example.other")
    declared = _make_app(tmp_path / "Applications" / "Declared.app", "org.example.declared")
    for name, app, bundle in (("owned", owned, "org.example.owned"), ("swapped", swapped, "org.example.mine"),
                              ("declared", declared, "org.example.declared")):
        (receipts / f"{name}.json").write_text(json.dumps({"path": str(app), "version": "1", "bundle_id": bundle}))
    removed, warnings = installer.prune([declared])
    assert removed == [str(owned)] and not owned.exists()
    assert swapped.exists() and warnings and not (receipts / "swapped.json").exists()
    assert declared.exists() and (receipts / "declared.json").exists()


def test_github_prune_keeps_the_receipt_when_removal_fails(tmp_path, monkeypatch):
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    app = tmp_path / "Old.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "org.old"}))
    (receipts / "old.json").write_text(json.dumps({"path": str(app), "version": "1", "bundle_id": "org.old"}))
    installer = app_installer.AppBundleInstaller(receipts, runner=lambda argv: _result(argv))

    def broken(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(app_installer.shutil, "rmtree", broken)
    removed, warnings = installer.prune([])
    assert removed == [] and warnings and (receipts / "old.json").exists()


def test_machine_arch_follows_sysctl_even_under_rosetta(monkeypatch):
    monkeypatch.setattr(app_installer.platform, "machine", lambda: "x86_64")
    assert app_installer.machine_arch(lambda argv: _result(argv, stdout=b"1\n")) == "arm64"
    assert app_installer.machine_arch(lambda argv: _result(argv, code=1)) == "x86_64"


def test_pake_signature_tracks_declaration_and_toolchain():
    app = pake.PakeApp("Docs", "http://127.0.0.1:1/", "", "--width 1")
    base = pake.signature(app, "rustc 1", "pake 3")
    assert base != pake.signature(pake.PakeApp("Docs", "http://127.0.0.1:1/", "", "--width 2"), "rustc 1", "pake 3")
    assert base != pake.signature(app, "rustc 2", "pake 3")


def _pake_runner(succeed=True):
    calls = []

    def run(argv, cwd=None, env=None, capture=True, timeout=None):
        calls.append((list(argv), cwd))
        if argv[0] == "/fake/pake":
            if not succeed:
                return _result(argv, 1)
            _make_app(Path(cwd) / "out" / "Docs.app", "com.pake.docs")
        elif argv[0] == "/usr/bin/ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)
    return run, calls


def test_pake_builds_only_when_the_signature_changes_and_records_ownership(tmp_path):
    run, calls = _pake_runner()
    work = tmp_path / "work" / "Docs"
    work.mkdir(parents=True)
    outside = tmp_path / "keep.png"
    outside.write_bytes(b"keep")
    (work / "icon.png").symlink_to(outside)
    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=work.parent, pake="/fake/pake", runner=run)
    icon = "data:image/png;base64,iVBORw0KGgo="
    app = pake.PakeApp("Docs", "http://127.0.0.1:1/", icon, "--width 1280")
    assert builder.needs_build(app, "sig1")
    assert builder.build(app, "sig1").status == "built"
    argv = calls[0][0]
    assert argv[:6] == ["/fake/pake", "http://127.0.0.1:1/", "--name", "Docs", "--targets", "app"]
    assert argv[6] == "--icon" and Path(argv[7]).suffix == ".png" and argv[-2:] == ["--width", "1280"]
    assert outside.read_bytes() == b"keep" and not (work / "icon.png").is_symlink()
    assert not builder.needs_build(app, "sig1") and builder.needs_build(app, "sig2")
    assert pake.managed_apps(tmp_path / "Applications", tmp_path / "state") == {"Docs"}
    assert not (builder.work_root / "Docs" / "out" / "Docs.app").exists()
    assert builder.stale([]) == ["Docs"]


def test_failed_pake_build_keeps_the_old_app_and_record(tmp_path):
    run, _ = _pake_runner(succeed=False)
    apps_dir = tmp_path / "Applications"
    _make_app(apps_dir / "Docs.app", "com.pake.docs", marker="old")
    builder = pake.PakeBuilder(apps_dir=apps_dir, state_dir=tmp_path / "state", work_root=tmp_path / "work",
                               pake="/fake/pake", runner=run)
    assert builder.build(pake.PakeApp("Docs", "u"), "sig").status == "failed"
    assert (apps_dir / "Docs.app" / "Contents" / "marker").read_text() == "old"


def test_pake_falls_back_to_the_app_inside_a_dmg(tmp_path):
    calls = []

    def run(argv, cwd=None, env=None, capture=True, timeout=None):
        calls.append(list(argv))
        if argv[0] == "/fake/pake":
            (Path(cwd) / "out").mkdir()
            (Path(cwd) / "out" / "Docs.dmg").write_bytes(b"dmg")
        elif argv[:2] == ["/usr/bin/hdiutil", "attach"]:
            mount = Path(argv[argv.index("-mountpoint") + 1])
            (mount / "Docs.app" / "Contents").mkdir(parents=True)
        elif argv[0] == "/usr/bin/ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)

    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=tmp_path / "work", pake="/fake/pake", runner=run)
    assert builder.build(pake.PakeApp("Docs", "http://d/"), "sig").status == "built"
    assert (tmp_path / "Applications" / "Docs.app").is_dir()
    assert not (builder.work_root / "Docs" / "Docs.app").exists()
    assert not (builder.work_root / "Docs" / "out" / "Docs.dmg").exists()
    assert any(argv[:2] == ["/usr/bin/hdiutil", "detach"] for argv in calls)


def test_pake_preserves_failed_install_outputs_until_next_build(tmp_path):
    app = pake.PakeApp("Docs", "https://example.test/")
    work_root = tmp_path / "pake-build"
    stage = work_root / "Docs"
    failed_output = stage / "out" / "package" / "Old.app"
    outside = _make_app(tmp_path / "outside" / "Keep.app")
    fail_copy = True

    def run(argv, cwd=None, **_):
        if argv[0] == "/fake/pake":
            assert not failed_output.exists()
            if fail_copy:
                (stage / "linked").symlink_to(outside.parent, target_is_directory=True)
                _make_app(failed_output)
            else:
                _make_app(Path(cwd) / "Docs.app", marker="new")
        elif argv[0] == "/usr/bin/ditto":
            if fail_copy:
                return _result(argv, code=1)
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)

    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=work_root, pake="/fake/pake", runner=run)
    assert builder.build(app, "sig").status == "failed"
    assert (failed_output / "Contents" / "Info.plist").is_file()
    fail_copy = False
    assert builder.build(app, "sig").status == "built"
    assert not failed_output.exists()
    assert not (stage / "Docs.app").exists()
    assert (outside / "Contents" / "Info.plist").is_file()
    assert (builder.apps_dir / "Docs.app" / "Contents" / "marker").read_text() == "new"


def test_pake_cleanup_failure_warns_without_invalidating_install(tmp_path, monkeypatch):
    def reject_cleanup(path):
        raise PermissionError(f"permission denied: {path}")

    monkeypatch.setattr(pake, "remove_path_safe", reject_cleanup)
    run, _ = _pake_runner()
    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=tmp_path / "pake-build", pake="/fake/pake", runner=run)
    app = pake.PakeApp("Docs", "https://example.test/")
    outcome = builder.build(app, "sig")
    assert outcome.status == "built" and "permission denied" in outcome.detail
    assert not builder.needs_build(app, "sig")
    assert (builder.work_root / "Docs" / "out" / "Docs.app").is_dir()


@pytest.mark.parametrize("link_work_root", [False, True])
def test_pake_refuses_symlinked_work_directories(tmp_path, link_work_root):
    outside = tmp_path / "outside"
    _make_app(outside / "Keep.app")
    work_root = tmp_path / "pake-build"
    if link_work_root:
        work_root.symlink_to(outside, target_is_directory=True)
    else:
        work_root.mkdir()
        (work_root / "Docs").symlink_to(outside, target_is_directory=True)
    run, calls = _pake_runner()
    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=work_root, pake="/fake/pake", runner=run)
    with pytest.raises(OSError, match="symlinked Pake work directory"):
        builder.build(pake.PakeApp("Docs", "https://example.test/"), "sig")
    assert calls == []
    assert list(outside.iterdir()) == [outside / "Keep.app"]


def test_pake_dry_run_does_not_touch_failed_staging(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "pake-apps.toml").write_text('[[apps]]\nname = "Docs"\nurl = "https://example.test/"\n')
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: "/fake/pake")
    cache = tmp_path / "cache"
    stage = _make_app(cache / "machine" / "pake-build" / "Docs" / "Docs.app", marker="failed build")
    profile = PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(cache),
                              machine={"packages_dir": str(packages)})

    def run(argv, **_):
        assert argv[-1] == "--version"
        return _result(argv, stdout=b"1.0\n")

    outcome = apps.run_pake_phase(profile, dry_run=True, runner=run)
    assert outcome.actions == ("build Docs <- https://example.test/",)
    assert (stage / "Contents" / "marker").read_text() == "failed build"
    assert not (home / "Applications").exists() and not (tmp_path / "state").exists()


def _managed_pake(home: Path) -> tuple[Path, Path]:
    prefix = home / ".local/share/node/npm-global"
    package = prefix / "lib/node_modules/pake-cli"
    (package / "bin").mkdir(parents=True)
    cli = package / "bin/pake.js"
    cli.touch()
    (prefix / "bin").mkdir()
    link = prefix / "bin/pake"
    link.symlink_to(cli)
    return link, package / "src-tauri/target"


def _pake_fingerprint(directory: Path, compiler: int, name: str = "lib-demo.json", *, stamp: int = 1) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / name
    data.write_text(json.dumps({"rustc": compiler}))
    os.utime(data, (stamp, stamp))
    return data


@pytest.mark.parametrize("mode", ["dry-run", "no-build", "failed-build", "successful-build"])
def test_pake_phase_prunes_only_proven_stale_cache(tmp_path, monkeypatch, mode):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    cli, target = _managed_pake(home)
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: str(cli))
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "pake-apps.toml").write_text('[[apps]]\nname = "Docs App"\nurl = "https://example.test/"\n')
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    profile = PlatformProfile(state_dir=str(state), cache_dir=str(cache), machine={"packages_dir": str(packages)})
    work = cache / "machine/pake-build"
    staged = _make_app(work / "Retired/Retired.app")
    active_work = _make_app(work / "Docs App/Docs App.app")
    installed = _make_app(home / "Applications/Retired.app")
    release = target / "aarch64-apple-darwin/release"
    host = target / "release"
    stale = _pake_fingerprint(release / "build/demo/1111111111111111/fingerprint", 10).parents[1]
    active = _pake_fingerprint(release / "build/demo/2222222222222222/fingerprint", 20).parents[1]
    same_compiler = _pake_fingerprint(release / "build/demo/3333333333333333/fingerprint", 20).parents[1]
    unknown = release / "build/demo/4444444444444444/fingerprint"
    unknown.mkdir(parents=True)
    (unknown / "lib-demo.json").write_text("malformed")
    stale_flat = _pake_fingerprint(host / ".fingerprint/demo-5555555555555555", 10).parent
    flat_build = host / "build/demo-5555555555555555"
    flat_build.mkdir(parents=True)
    os.utime(flat_build, (1, 1))
    flat_dep = host / "deps/libdemo-5555555555555555.rlib"
    flat_dep.parent.mkdir()
    flat_dep.touch()
    os.utime(flat_dep, (1, 1))
    unknown_dep = host / "deps/libdemo-6666666666666666.rlib"
    unknown_dep.touch()
    incremental = release / "incremental/keep"
    incremental.mkdir(parents=True)
    old_binary, active_binary = release / "pake-retired", release / "pake-docs-app"
    manual_binary = release / "pake-manual"
    for binary in (old_binary, active_binary, manual_binary):
        binary.touch()
        binary.chmod(0o755)
    state_dir = state / "machine/pake-apps"
    if mode == "no-build":
        _make_app(home / "Applications/Docs App.app")
        state_dir.mkdir(parents=True)
        app = pake.PakeApp("Docs App", "https://example.test/")
        (state_dir / "Docs App.json").write_text(pake.PakeRecord(
            managed_by=pake.MANAGED_BY, name=app.name, url=app.url,
            sig=pake.signature(app, "test-version", "test-version"),
        ).model_dump_json())

    def run(argv, cwd=None, **_):
        if argv[-1] == "--version":
            return _result(argv, stdout=b"test-version\n")
        if Path(argv[0]) == cli:
            assert mode not in {"dry-run", "no-build"}
            if mode == "failed-build":
                return _result(argv, code=1)
            _pake_fingerprint(release / "build/pake/7777777777777777/fingerprint", 20,
                              "bin-pake.json", stamp=2_500_000_000)
            _make_app(Path(cwd) / "out/Docs App.app")
        elif argv[0] == "/usr/bin/ditto":
            shutil.copytree(argv[1], argv[2], symlinks=True)
        return _result(argv)

    outcome = apps.run_pake_phase(profile, dry_run=mode == "dry-run", runner=run)
    assert outcome.failed == (mode == "failed-build")
    assert all(path.exists() == (mode != "successful-build") for path in (stale, stale_flat, flat_build, flat_dep))
    assert all(path.exists() == (mode in {"dry-run", "failed-build"}) for path in (staged, old_binary))
    assert all(path.exists() for path in (active, same_compiler, unknown, unknown_dep, incremental,
                                          active_binary, manual_binary, installed))
    if mode in {"dry-run", "no-build"}:
        assert active_work.is_dir()
    if mode == "dry-run":
        assert f"prune stale Pake cache {old_binary}" in outcome.actions
        assert not (work.parent / ".pake-build.lock").exists()


def test_pake_cache_cleanup_warns_and_does_not_follow_symlinks(tmp_path, monkeypatch):
    cli, target = _managed_pake(tmp_path)
    outside = tmp_path / "outside"
    release = outside / "release"
    release.mkdir(parents=True)
    old_binary = release / "pake-retired"
    old_binary.touch()
    old_binary.chmod(0o755)
    target.parent.mkdir()
    target.symlink_to(outside, target_is_directory=True)
    builder = pake.PakeBuilder(apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
                               work_root=tmp_path / "pake-build", pake=str(cli), runner=_pake_runner()[0])
    staged = _make_app(builder.work_root / "Retired/Retired.app")
    (builder.work_root / "Foreign").symlink_to(outside, target_is_directory=True)

    def fail_clean(path):
        raise PermissionError(f"cannot remove {path}")

    monkeypatch.setattr(pake, "remove_path_safe", fail_clean)
    actions, warnings = builder.prune_stale_cache([], cli.parent.parent, dry_run=False)
    assert not actions and len(warnings) == 1 and str(staged.parent) in warnings[0]
    assert staged.is_dir() and old_binary.is_file()


def test_one_failing_pake_app_does_not_stop_the_others(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "pake-apps.toml").write_text('[[apps]]\nname = "A"\nurl = "http://a/"\n[[apps]]\nname = "B"\nurl = "http://b/"\n')
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: "/fake/pake")
    built = []

    def build(self, app, sig):
        if app.name == "A":
            raise OSError("disk full")
        built.append(app.name)
        return pake.PakeOutcome(app.name, "built")

    monkeypatch.setattr(pake.PakeBuilder, "build", build)
    profile = PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"),
                              machine={"packages_dir": str(packages)})
    outcome = apps.run_pake_phase(profile, dry_run=False, runner=lambda *a, **k: _result(a[0] if a else []))
    assert built == ["B"] and outcome.status == "failed" and "disk full" in outcome.message


def test_unmanaged_pake_audit_finds_unrecorded_and_system_copies(tmp_path):
    apps_dir, system, state = tmp_path / "Applications", tmp_path / "System", tmp_path / "state"
    _make_app(apps_dir / "Loose.app", "com.pake.loose")
    _make_app(apps_dir / "Other.app", "org.example.other")
    _make_app(system / "Web.app", "com.pake.web")
    assert pake.unmanaged_pake_apps([apps_dir, system], apps_dir, state) == [
        str(apps_dir / "Loose.app"), str(system / "Web.app"),
    ]


class FakeFonts:
    def __init__(self, registered, unreadable=()):
        self.registry = set(registered)
        self.unreadable_paths = set(unreadable)
        self.added, self.dropped = [], []

    def registered(self, prefix):
        return sorted(path for path in self.registry if path.startswith(str(prefix) + "/"))

    def unreadable(self, paths):
        return [path for path in paths if path in self.unreadable_paths]

    def add(self, paths):
        self.added += paths
        self.registry |= set(paths)
        return []

    def drop(self, paths):
        self.dropped += paths
        self.registry -= set(paths)
        return []


def _font(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"font")
    return str(path)


def test_font_plan_diffs_scoped_original_urls_without_following_links(tmp_path):
    root = tmp_path.resolve() / "texlive"
    root.mkdir()
    first, second = root / "Already there.otf", root / "New.TTC"
    first.touch()
    second.touch()
    (root / "not-font.txt").touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "other.ttf").touch()
    (root / "linked-dir").symlink_to(outside, target_is_directory=True)
    (root / "linked.ttf").symlink_to(first)
    missing, unrelated = root / "missing.ttf", outside / "other.ttf"
    plan = mactex.plan_font_registration(root, registered_urls=(first.resolve().as_uri(), missing.resolve().as_uri(), unrelated.as_uri()))
    assert plan.register == (second.resolve().as_uri(),)
    assert plan.unchanged == (first.resolve().as_uri(),)
    assert plan.unregister == (missing.resolve().as_uri(),)
    assert mactex.plan_font_registration(root / "linked-dir").register == ()


def test_newest_texlive_fonts_replace_older_years_and_honor_excludes(tmp_path):
    parent = tmp_path / "texlive"
    old = _font(parent / "2025" / "texmf-dist" / "fonts" / "opentype" / "a.otf")
    keep = _font(parent / "2026" / "texmf-dist" / "fonts" / "opentype" / "public" / "lm" / "lm.otf")
    bad = _font(parent / "2026" / "texmf-dist" / "fonts" / "truetype" / "bad.ttf")
    skip = _font(parent / "2026" / "texmf-dist" / "fonts" / "opentype" / "skip" / "x.otf")
    foreign = str(tmp_path / "Library" / "Fonts" / "user.otf")
    fonts = FakeFonts({old, foreign}, unreadable={bad})
    result = mactex.sync_texlive_fonts(parent, fonts, excludes=["opentype/skip/*"])
    assert fonts.dropped == [old] and fonts.added == [keep] and foreign in fonts.registry
    assert (result.status, result.added, result.dropped, result.excluded) == ("changed", 1, 1, 1)
    assert result.unreadable == (bad,) and skip not in fonts.registry


def test_removed_texlive_drops_every_registration_under_its_parent(tmp_path):
    parent = tmp_path / "texlive"
    parent.mkdir()
    stale = str(parent / "2024" / "texmf-dist" / "fonts" / "x.otf")
    fonts = FakeFonts({stale})
    assert mactex.sync_texlive_fonts(parent, fonts).status == "changed" and fonts.dropped == [stale]
    assert mactex.sync_texlive_fonts(parent, FakeFonts(set())).status == "skipped"


def test_coretext_actuator_batches_through_the_swift_helper(tmp_path):
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        return _result(argv, stdout=b"/usr/local/texlive/2026/a.otf\n")

    assert mactex.helper_path().is_file()
    fonts = mactex.CoreTextFonts(runner=runner, helper=tmp_path / "helper.swift")
    assert fonts.registered(Path("/usr/local/texlive")) == ["/usr/local/texlive/2026/a.otf"]
    fonts.add([f"/f/{n}.otf" for n in range(501)])
    assert calls[0][2:] == ["list", "/usr/local/texlive"]
    assert [len(argv) - 3 for argv in calls[1:]] == [500, 1]


def test_hammerspoon_loader_and_packaged_init(tmp_path):
    assert hammerspoon.PACKAGED_INIT.is_file()
    home = tmp_path / "home"
    home.mkdir()
    assert hammerspoon.install_loader(home, dry_run=True) is True
    assert not hammerspoon.loader_path(home).exists()
    assert hammerspoon.install_loader(home, dry_run=False) is True
    assert hammerspoon.check(home, app_path=tmp_path / "missing.app") == hammerspoon.HammerspoonCheck(False, True)
    assert hammerspoon.install_loader(home, dry_run=False) is False
