"""App, font, Hammerspoon, and `macctl list` adapter tests (fake fetchers, fake brew, temp HOME)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from machine_fakes import FakeRunner, make_profile, result
from mpcli import inventory
from mpcli.installers import apps, fonts, hammerspoon
from mpcli.plugins import ExternalInventorySpec

GITHUB = '''[[apps]]
name = "viewer"
repo = "o/viewer"
target = "{target}"
asset_regex_arm64 = "arm64\\\\.zip$"
asset_regex_x86_64 = "x64\\\\.zip$"
archive_type = "zip"
'''


class Fetcher:
    def __init__(self, documents):
        self.documents = documents

    def text(self, url, headers=None):
        return self.documents[url]

    def download(self, url, destination):
        raise AssertionError("dry runs never download")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    return home


def _release(asset_name="app-arm64.zip", tag="v2"):
    return json.dumps({"tag_name": tag, "assets": [
        {"name": asset_name, "browser_download_url": "https://dl/a", "digest": ""},
        {"name": "app-x64.zip", "browser_download_url": "https://dl/b", "digest": ""}]})


def test_github_dry_run_plans_installs_and_receipt_owned_removals(tmp_path, home, monkeypatch):
    monkeypatch.setattr("mpcli.installers.app_installer.machine_arch", lambda runner=None: "arm64")
    packages = tmp_path / "packages"
    packages.mkdir()
    target = tmp_path / "Applications" / "Viewer.app"
    (packages / "github-apps.toml").write_text(GITHUB.format(target=target))
    receipts = tmp_path / "state" / "machine" / "github-apps"
    receipts.mkdir(parents=True)
    (receipts / "retired.json").write_text(json.dumps({"path": "/Applications/Old.app", "version": "1"}))
    fetcher = Fetcher({"https://api.github.com/repos/o/viewer/releases/latest": _release()})
    outcome = apps.run_github_apps_phase(make_profile(tmp_path, packages_dir=packages), dry_run=True,
                                         runner=FakeRunner(strict=True), fetcher=fetcher)
    assert outcome.actions == (f"install viewer v2 -> {target}", "remove undeclared /Applications/Old.app")
    assert (receipts / "retired.json").exists()


def test_github_resolution_failure_skips_pruning(tmp_path, home, monkeypatch):
    monkeypatch.setattr("mpcli.installers.app_installer.machine_arch", lambda runner=None: "arm64")
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "github-apps.toml").write_text(GITHUB.format(target=tmp_path / "V.app"))
    fetcher = Fetcher({"https://api.github.com/repos/o/viewer/releases/latest": _release("nothing.tar")})
    outcome = apps.run_github_apps_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False,
                                         runner=FakeRunner(strict=True), fetcher=fetcher)
    assert outcome.status == "failed" and "matches" in outcome.message


def test_missing_github_declaration_skips_and_unknown_names_are_reported(tmp_path, home):
    packages = tmp_path / "packages"
    packages.mkdir()
    assert apps.run_github_apps_phase(make_profile(tmp_path, packages_dir=packages), dry_run=True).status == "skipped"
    (packages / "github-apps.toml").write_text(GITHUB.format(target=tmp_path / "V.app"))
    outcome = apps.run_github_apps_phase(make_profile(tmp_path, packages_dir=packages), dry_run=True, only=["nope"])
    assert outcome.status == "failed" and "Not declared" in outcome.message


def test_sourceforge_phase_preserves_scoped_dry_run(tmp_path, home):
    packages = tmp_path / "packages"
    packages.mkdir()
    profile = make_profile(tmp_path, packages_dir=packages)
    declaration = packages / "sourceforge-apps.toml"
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
            return ("<rss><channel><item><title>viewer-arm64.zip</title>"
                    "<link>https://downloads.example.invalid/viewer.zip</link></item></channel></rss>")

    fake = FakeRunner(strict=True).on("/usr/sbin/sysctl", "-in", "hw.optional.arm64", reply="1\n")
    outcome = apps.run_sourceforge_apps_phase(profile, dry_run=True, runner=fake, fetcher=Feed(), only=("Viewer",))
    assert outcome.status == "changed", outcome.message
    assert outcome.actions == (f"install Viewer viewer-arm64.zip -> {target}",)
    assert not target.exists()


def test_pake_phase_skips_without_declaration(tmp_path, home):
    packages = tmp_path / "packages"
    packages.mkdir()
    profile = make_profile(tmp_path, packages_dir=packages)
    assert apps.run_pake_phase(profile, dry_run=True).status == "ok"


def test_pake_without_the_cli_fails_clearly(tmp_path, home, monkeypatch):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "pake-apps.toml").write_text('[[apps]]\nname = "Docs"\nurl = "http://127.0.0.1:1/"\n')
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: None)
    outcome = apps.run_pake_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=FakeRunner())
    assert outcome.status == "failed" and "pake-cli" in outcome.message


def test_fonts_phase_skips_without_texlive(tmp_path, home):
    fake = FakeRunner().on("/usr/bin/swift", reply="")
    outcome = fonts.run_fonts_phase(make_profile(tmp_path), dry_run=False, runner=fake,
                                    texlive_parent=tmp_path / "texlive")
    assert outcome.status == "skipped" and fake.argvs()[0][2] == "list"


def test_hammerspoon_phase_writes_the_loader_once(tmp_path, home):
    profile = make_profile(tmp_path)
    first = hammerspoon.run_hammerspoon_phase(profile, dry_run=False)
    assert first.status == "changed" and (home / ".hammerspoon" / "init.lua").is_file()
    assert hammerspoon.run_hammerspoon_phase(profile, dry_run=False).status == "ok"


def test_dense_groups_wrap_with_a_hanging_indent():
    lines = inventory.dense_group("brew/formula", [f"pkg{n:03d}" for n in range(40)], width=60)
    assert lines[0].startswith("[brew/formula] (40) pkg000, ") and all(len(line) <= 60 for line in lines)
    assert lines[1].startswith(" " * len("[brew/formula] (40) "))
    assert inventory.dense_group("x", []) == []


def test_inventory_computes_dependencies_pending_missing_and_external_providers(tmp_path, home, monkeypatch):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text(
        'taps = ["acme/tools"]\nformulae = ["jq", "acme/tools/widget", "absent"]\ncasks = ["viewer"]\n')
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: "/b/brew")
    monkeypatch.setattr("mpcli.brew.detect_self_homebrew_pin", lambda executable=None: (None, None))
    monkeypatch.setattr(inventory.shutil, "which", lambda name, path=None: None)
    ext_bin = tmp_path / "ext-inv"
    ext_bin.write_text("#!/bin/sh\n")
    ext_bin.chmod(0o755)
    ext_payload = json.dumps({
        "selection": {"ext/item": ["alpha"]},
        "dependencies": {"ext": []},
        "pending_deletion": {"ext": ["old"]},
        "missing": {"ext/item": ["beta"]},
    })
    fake = (FakeRunner()
            .on("/b/brew", "list", "--formula", "--installed-on-request", reply="jq\nwidget\nstray\n")
            .on("/b/brew", "list", "--formula", "--no-installed-on-request", reply="oniguruma\norphan\n")
            .on("/b/brew", "list", "--cask", reply="viewer\nextra-cask\n")
            .on("/b/brew", "tap", reply="acme/tools\nold/tap\n")
            .on("/b/brew", "deps", reply="oniguruma\nother/tap/libx\n:macOS >= 14\n:Acme/tools/req-cask\n")
            .on(str(ext_bin), "inventory", "--json", reply=ext_payload))
    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        external_inventory=[
            ExternalInventorySpec(name="ext", argv=[str(ext_bin), "inventory", "--json"]),
            ExternalInventorySpec(name="absent-tool", argv=["nonexistent-tool-xyz", "inventory"]),
        ],
    )
    report = inventory.collect_inventory(profile, runner=fake)
    assert report.selected["brew/formula"] == {"jq", "widget", "absent"}
    assert report.selected["ext/item"] == {"alpha"}
    assert report.dependencies["brew/formula"] == {"oniguruma"}
    assert report.dependencies["brew/tap"] == {"other/tap"}
    assert report.pending["brew/formula"] == {"stray", "orphan"} and report.pending["brew/cask"] == {"extra-cask"}
    assert report.pending["ext"] == {"old"}
    assert report.pending["brew/tap"] == {"old/tap"} and report.missing["brew/formula"] == {"absent"}
    assert report.missing["ext/item"] == {"beta"}
    deps_call = next(argv for argv in fake.argvs() if argv[1] == "deps")
    assert deps_call[2:6] == ["--union", "--full-name", "--installed", "--include-requirements"]
    text = inventory.render_inventory(report)
    for header in ("=== Selected", "=== Dependencies", "=== Pending deletion", "=== Missing"):
        assert header in text
    assert "[ext/item] (1) alpha" in text
    assert any("absent-tool inventory skipped" in note for note in report.notes)


def test_vscode_closure_follows_extension_dependencies(tmp_path):
    root = tmp_path / "extensions"
    for folder, manifest in (("a", {"publisher": "Pub", "name": "A", "extensionDependencies": ["pub.b"]}),
                             ("b", {"publisher": "pub", "name": "b"}), ("c", {"publisher": "pub", "name": "c"})):
        (root / folder).mkdir(parents=True)
        (root / folder / "package.json").write_text(json.dumps(manifest))
    assert inventory.vscode_closure({"pub.a"}, {"pub.a", "pub.b", "pub.c"}, root) == {"pub.a", "pub.b"}
