"""Relocated tests for mpcli.installers (hammerspoon, mactex, pake, app_installer, apps) and profile templates."""

from __future__ import annotations

import json
from pathlib import Path
import plistlib
import re
import shutil
import subprocess

import pytest

from mpcore.process import ProcessResult
from mpcli.installers import app_installer, apps, hammerspoon, mactex, pake
from mpcli.manifest import PlatformProfile, build_adapters, load_profile


def _result(argv, code=0, stdout=b""):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=b"", timed_out=False, duration_ms=0)


def _profile(tmp_path: Path, **fields) -> PlatformProfile:
    return PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"), **fields)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("MACOS_PLATFORM_HOST_DIR", raising=False)
    return home


def test_sourceforge_phase_preserves_scoped_dry_run_relocated(tmp_path: Path):
    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text(
        f'state_dir: "{tmp_path / "state"}"\ncache_dir: "{tmp_path / "cache"}"\n'
        'machine: {packages_dir: .}\n'
    )
    profile = load_profile(profile_file)
    declaration = tmp_path / "sourceforge-apps.toml"
    missing = apps.run_sourceforge_apps_phase(profile, dry_run=True)
    assert (missing.status, missing.exit_code) == ("skipped", 0)
    assert "sourceforge-apps.toml" in missing.message

    target = tmp_path / "Viewer.app"
    declaration.write_text(f'''[[apps]]
name = "Viewer"
project = "viewer"
path_scope = "/releases"
target = "{target}"
asset_regex_arm64 = 'arm64[.]zip$'
asset_regex_x86_64 = 'x64[.]zip$'
archive_type = "zip"
''')

    class Feed:
        def text(self, url):
            assert url == "https://sourceforge.net/projects/viewer/rss?path=/releases"
            return (
                "<rss><channel><item><title>viewer-arm64.zip</title>"
                "<link>https://downloads.example.invalid/viewer.zip</link></item></channel></rss>"
            )

    def arch_probe(argv, **kwargs):
        assert argv == ["/usr/sbin/sysctl", "-in", "hw.optional.arm64"]
        return _result(argv, stdout=b"1\n")

    result = apps.run_sourceforge_apps_phase(profile, dry_run=True, runner=arch_probe, fetcher=Feed(), only=("Viewer",))
    assert result.status == "changed", result.message
    assert result.actions == (f"install Viewer viewer-arm64.zip -> {target}",)
    assert not target.exists()


def test_font_plan_diffs_scoped_original_urls_without_following_links(tmp_path: Path):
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
    plan = mactex.plan_font_registration(
        root, registered_urls=(first.resolve().as_uri(), missing.resolve().as_uri(), unrelated.as_uri())
    )
    assert plan.register == (second.resolve().as_uri(),)
    assert plan.unchanged == (first.resolve().as_uri(),)
    assert plan.unregister == (missing.resolve().as_uri(),)
    # A symlinked root itself is not followed (legacy `find ROOT -type f` lists nothing there).
    assert mactex.plan_font_registration(root / "linked-dir").register == ()


def test_font_plan_follows_symlinked_ancestors_and_keeps_their_spelling(tmp_path: Path):
    real = tmp_path.resolve() / "real"
    fonts = real / "fonts"
    fonts.mkdir(parents=True)
    (fonts / "a.otf").touch()
    alias = tmp_path.resolve() / "alias"
    alias.symlink_to(real, target_is_directory=True)
    plan = mactex.plan_font_registration(alias / "fonts")
    assert plan.register == ((alias / "fonts" / "a.otf").as_uri(),)


def test_font_plan_ignores_invalid_registered_urls(tmp_path: Path):
    root = tmp_path.resolve()
    font = root / "bad%GG.ttf"
    font.touch()
    valid = (root / "stale.ttf").as_uri()
    malformed = tuple(f"{root.as_uri()}/{name}" for name in ("bad%GG.ttf", "bad%.ttf", "bad%FF.ttf", "bad%00.ttf"))
    plan = mactex.plan_font_registration(root, registered_urls=(*malformed, valid))
    assert plan.register == (font.as_uri(),)
    assert plan.unchanged == ()
    assert plan.unregister == (valid,)


def test_hammerspoon_phase_writes_the_loader_once(tmp_path: Path, home: Path):
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    profile = _profile(tmp_path, machine={"host_dir": str(host_dir)})
    first = hammerspoon.run_hammerspoon_phase(profile, dry_run=False)
    assert first.status == "changed" and (home / ".hammerspoon" / "init.lua").is_file()
    assert hammerspoon.run_hammerspoon_phase(profile, dry_run=False).status == "ok"


def test_legacy_receipts_and_pake_signatures_import_without_rebuilds(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    legacy = tmp_path / "legacy"
    app = pake.PakeApp("Docs", "http://127.0.0.1:1/", "data:image/png;base64,AAAA", "--width 1280")
    legacy_sig = subprocess.run(
        ["/bin/sh", "-c", 'printf "%s\\n" "$@" | shasum -a 256 | cut -d" " -f1', "sh",
         app.name, app.url, app.icon, app.flags, "rustc 1", "pake 3"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert legacy_sig == pake.signature(app, "rustc 1", "pake 3")  # byte-identical to the legacy formula
    (legacy / "pake-apps").mkdir(parents=True)
    (legacy / "pake-apps" / "Docs.sig").write_text(f"managed-by=pake-sync\nsig={legacy_sig}\nname=Docs\nurl={app.url}\n")
    (legacy / "github-apps").mkdir()
    (legacy / "github-apps" / "texstudio.state").write_text("path=/Applications/texstudio.app\nversion=4.9\nbundle_id=org.x\n")
    profile = _profile(tmp_path)
    actions = apps.import_legacy_state(profile, legacy)
    assert len(actions) == 2 and (legacy / "pake-apps" / "Docs.sig").exists()
    state = tmp_path / "state" / "machine"
    receipt = json.loads((state / "github-apps" / "texstudio.json").read_text())
    assert receipt == {"path": "/Applications/texstudio.app", "version": "4.9", "bundle_id": "org.x"}
    apps_dir = tmp_path / "home" / "Applications"
    (apps_dir / "Docs.app").mkdir(parents=True)
    builder = pake.PakeBuilder(
        apps_dir=apps_dir, state_dir=state / "pake-apps", work_root=tmp_path / "w",
        pake="/fake/pake", runner=lambda *a, **k: pytest.fail("no rebuild"),
    )
    assert not builder.needs_build(app, legacy_sig)
    assert apps.import_legacy_state(profile, legacy) == []  # idempotent; existing state wins


def test_machine_arch_follows_sysctl_even_under_rosetta(monkeypatch):
    monkeypatch.setattr(app_installer.platform, "machine", lambda: "x86_64")
    assert app_installer.machine_arch(lambda argv: _result(argv, stdout=b"1\n")) == "arm64"
    assert app_installer.machine_arch(lambda argv: _result(argv, code=1)) == "x86_64"


def test_one_failing_pake_app_does_not_stop_the_others(tmp_path: Path, monkeypatch):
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
    profile = _profile(tmp_path, machine={"packages_dir": str(packages)})
    outcome = apps.run_pake_phase(profile, dry_run=False, runner=lambda *a, **k: _result(a[0] if a else []))
    assert built == ["B"] and outcome.status == "failed" and "disk full" in outcome.message


def test_pake_falls_back_to_the_app_inside_a_dmg(tmp_path: Path):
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

    builder = pake.PakeBuilder(
        apps_dir=tmp_path / "Applications", state_dir=tmp_path / "state",
        work_root=tmp_path / "work", pake="/fake/pake", runner=run,
    )
    assert builder.build(pake.PakeApp("Docs", "http://d/"), "sig").status == "built"
    assert (tmp_path / "Applications" / "Docs.app").is_dir()
    assert any(argv[:2] == ["/usr/bin/hdiutil", "detach"] for argv in calls)


def test_github_prune_keeps_the_receipt_when_removal_fails(tmp_path: Path, monkeypatch):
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


def test_profile_templates_validate_and_base_formula_has_no_heavy_dependencies(tmp_path: Path):
    root = Path(__file__).resolve().parents[3]
    profiles = root / "config-private/profiles"
    if not (profiles / "minimal.yaml").is_file():
        pytest.skip("config-private profile templates not checked out")
    minimal, full = (load_profile(profiles / name) for name in ("minimal.yaml", "full-example.yaml"))
    assert minimal.enabled_modules == []
    for profile in (minimal, full):
        assert profile.state_dir == "~/Library/Application Support/mactrl"
        assert profile.cache_dir == "~/Library/Caches/mactrl"

    tap = "example/macos-platform"
    bundles = [f"{tap}/macos-platform{suffix}" for suffix in ("", "-gateway", "-documents", "-integrations")]
    inventory = ("\n".join([*bundles, "openconnect", "other/tap/macos-platform"]) + "\n").encode()

    def runner(argv):
        assert argv == ["brew", "list", "--formula", "--full-name", "-1"]
        return _result(argv, stdout=inventory)

    def selected(profile):
        adapters = build_adapters(profile, runner=runner, plist_dir=tmp_path)
        brew, desired = next((adapter, items) for adapter, items in adapters if adapter.name == "packages:brew")
        assert brew.verify(desired)
        assert {item.id for item in brew.inspect() if item.managed} == {item.id for item in desired}
        return {item.id for _, items in adapters for item in items}

    base = selected(minimal)
    assert base == {bundles[0], "org.macos-platform.tcc-anchor"}
    assert selected(full.model_copy(update={"enabled_modules": []})) == base
    default = selected(full)
    assert default - base == {*bundles[1:], "org.macos-platform.frontdoor"}
    assert selected(full.model_copy(update={"enabled_modules": [*full.enabled_modules, "vpn"]})) - default == {
        "openconnect", "org.macos-platform.vpn",
    }
    tap_docs = (root / "homebrew-tap/README.md").read_text()
    assert all(f"`{formula}`" in tap_docs for formula in bundles)
    formula = (root / "homebrew-tap/Formula/macos-platform.rb").read_text()
    declarations = re.findall(r"^\s*depends_on\b\s*(.+)", formula, re.M)
    dependencies = {
        (quoted or symbol).rsplit("/", 1)[-1]
        for declaration in declarations
        for quoted, symbol in re.findall(r'''["']([\w@.+/-]+)["']|:([\w@.+-]+)''', declaration)
    }
    banned = {"docker", "orbstack", "go", "tesseract", "libreoffice", "mactex", "poppler", "qpdf", "graphiti", "rime", "xcode"}
    assert "python@3.14" in dependencies
    assert not {dependency.casefold().split("@", 1)[0] for dependency in dependencies} & banned
