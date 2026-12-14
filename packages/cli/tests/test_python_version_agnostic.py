"""Version-agnostic Python toolchain: package asset link farm and live-interpreter detection.

Consumers record `<assets_root>/<package>` instead of a versioned site-packages path, so the
Python phase must re-point those links on every run and must never uninstall an interpreter that
a live process still executes or maps (including processes started through `~/.local/bin/python3`,
whose command line hides the versioned interpreter).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from packaging.version import Version
import pytest

from machine_fakes import FakeRunner, make_profile, result
from mpcli.machine import machine_context
from mpcli.toolchains import ToolchainError, python

UV = "/fake/uv"
LIST = "cpython-3.15.3-macos-aarch64-none <download available>\n"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("MACTRL_ASSETS_DIR", raising=False)
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: UV if name == "uv" else None)
    monkeypatch.setattr("mpcli.toolchains.python.find_tool", lambda ctx, name, *extra: UV if name == "uv" else None)
    return home


def _uv_dir(home: Path) -> Path:
    return home / ".local" / "share" / "uv" / "python"


def _interpreter(home: Path, version: str) -> Path:
    bin_dir = _uv_dir(home) / f"cpython-{version}-macos-aarch64-none" / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / "python3.15"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


def _site_assets(home: Path, version: str, package: str) -> Path:
    assets = (_uv_dir(home) / f"cpython-{version}-macos-aarch64-none" / "lib" / "python3.15"
              / "site-packages" / package / "assets")
    assets.mkdir(parents=True)
    return assets


def _packages(tmp_path: Path) -> Path:
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "python-requirements.txt").write_text("textual\n")
    (packages / "python-overrides.txt").write_text("pydantic>=2\n")
    (packages / "python-import-checks.txt").write_text("import json\n")
    return packages


def _lsof(*paths: Path | str) -> str:
    """`lsof -F n` records: this process first, then one foreign PID per mapped path."""
    out = f"p{os.getpid()}\nftxt\nn/usr/lib/dyld\n"
    for index, path in enumerate(paths):
        out += f"p{4000 + index}\nftxt\nn{path}\n"
    return out


def _phase_fake(target: Path, *, assets, ps: str = "", lsof=None) -> FakeRunner:
    return (
        FakeRunner()
        .on(UV, "python", "list", reply=LIST)
        .on(UV, "python", "find", reply=f"{target}\n")
        .on(str(target), "-I", reply=assets)
        .on(str(target), reply=0)
        .on("/bin/ps", reply=ps)
        .on(python.LSOF, reply=_lsof() if lsof is None else lsof)
        .on(UV)
    )


def _uninstalled(fake: FakeRunner) -> list[str]:
    return [argv[3] for argv in fake.argvs() if argv[:3] == [UV, "python", "uninstall"]]


def _manifest_names(path: Path) -> list[str]:
    return path.read_text().splitlines()


# --- link_package_assets ---------------------------------------------------------------------


def test_asset_link_created_then_repointed_on_version_switch_and_idempotent(tmp_path, home):
    root, manifest = tmp_path / "assets", tmp_path / "state" / python.ASSET_MANIFEST
    old = _site_assets(home, "3.15.2", "mpdemo")
    changed, removed, problems = python.link_package_assets({"mpdemo": old}, root, manifest)
    assert (changed, removed, problems) == (["mpdemo"], [], [])
    assert os.readlink(root / "mpdemo") == str(old)
    assert _manifest_names(manifest) == ["mpdemo"]

    new = _site_assets(home, "3.15.3", "mpdemo")
    (new / "tmux.conf").write_text("new\n")
    changed, removed, problems = python.link_package_assets({"mpdemo": new}, root, manifest)
    assert (changed, removed, problems) == (["mpdemo"], [], [])
    assert os.readlink(root / "mpdemo") == str(new)
    assert (root / "mpdemo" / "tmux.conf").read_text() == "new\n"

    changed, removed, problems = python.link_package_assets({"mpdemo": new}, root, manifest)
    assert (changed, removed, problems) == ([], [], [])
    assert os.readlink(root / "mpdemo") == str(new)


def test_asset_link_targets_the_stable_spelling_of_the_asset_dir(tmp_path):
    prefix = tmp_path / "brew"
    cellar_assets = prefix / "Cellar" / "demo" / "1.0" / "lib" / "demo" / "assets"
    cellar_assets.mkdir(parents=True)
    (prefix / "opt").mkdir()
    (prefix / "opt" / "demo").symlink_to(prefix / "Cellar" / "demo" / "1.0")
    root, manifest = tmp_path / "assets", tmp_path / "state" / python.ASSET_MANIFEST
    python.link_package_assets({"demo": cellar_assets}, root, manifest)
    assert os.readlink(root / "demo") == str(prefix / "opt" / "demo" / "lib" / "demo" / "assets")


def test_asset_links_prune_only_manifest_owned_symlinks(tmp_path, home):
    root, manifest = tmp_path / "assets", tmp_path / "state" / python.ASSET_MANIFEST
    keep = _site_assets(home, "3.15.3", "keep")
    gone = _site_assets(home, "3.15.3", "gone")
    lost = _site_assets(home, "3.15.2", "lost")
    python.link_package_assets({"keep": keep, "gone": gone, "lost": lost}, root, manifest)
    (root / "foreign").symlink_to(tmp_path)

    # `gone` is no longer declared; `lost` is declared but has no asset dir in the new interpreter.
    changed, removed, problems = python.link_package_assets({"keep": keep, "lost": None}, root, manifest)
    assert changed == []
    assert removed == ["gone", "lost"]
    assert len(problems) == 1 and "lost" in problems[0]
    assert not (root / "gone").is_symlink() and not (root / "lost").is_symlink()
    assert os.readlink(root / "keep") == str(keep)
    assert os.readlink(root / "foreign") == str(tmp_path)
    assert _manifest_names(manifest) == ["keep"]


def test_asset_links_never_replace_or_delete_a_non_symlink(tmp_path, home):
    root, manifest = tmp_path / "assets", tmp_path / "state" / python.ASSET_MANIFEST
    (root / "realdir").mkdir(parents=True)
    (root / "realdir" / "user.conf").write_text("mine\n")
    (root / "realfile").write_text("mine\n")
    manifest.parent.mkdir(parents=True)
    manifest.write_text("realdir\nrealfile\n")

    declared = {"realdir": _site_assets(home, "3.15.3", "realdir")}
    changed, removed, problems = python.link_package_assets(declared, root, manifest)
    assert changed == [] and removed == []
    assert len(problems) == 1 and "realdir" in problems[0] and "not a symlink" in problems[0]
    assert (root / "realdir" / "user.conf").read_text() == "mine\n" and not (root / "realdir").is_symlink()
    assert (root / "realfile").read_text() == "mine\n" and not (root / "realfile").is_symlink()
    assert _manifest_names(manifest) == []


def test_asset_links_dry_run_reports_the_plan_without_touching_disk(tmp_path, home):
    root, manifest = tmp_path / "assets", tmp_path / "state" / python.ASSET_MANIFEST
    old = _site_assets(home, "3.15.2", "mpdemo")
    stale = _site_assets(home, "3.15.2", "stale")
    python.link_package_assets({"mpdemo": old, "stale": stale}, root, manifest)
    before = manifest.read_bytes()

    new = _site_assets(home, "3.15.3", "mpdemo")
    changed, removed, problems = python.link_package_assets({"mpdemo": new}, root, manifest, dry_run=True)
    assert (changed, removed, problems) == (["mpdemo"], ["stale"], [])
    assert os.readlink(root / "mpdemo") == str(old)
    assert os.readlink(root / "stale") == str(stale)
    assert manifest.read_bytes() == before


# --- discover_package_assets -----------------------------------------------------------------


def test_discover_package_assets_runs_one_isolated_probe_and_parses_it(tmp_path):
    py = tmp_path / "python3.15"
    listing = [["gone", None], ["mpdemo", "/x/site-packages/mpdemo/assets"]]
    fake = FakeRunner(strict=True).on(str(py), "-I", "-c", reply=json.dumps(listing))
    ctx = machine_context(make_profile(tmp_path), runner=fake)
    assert python.discover_package_assets(ctx, py) == {
        "gone": None, "mpdemo": Path("/x/site-packages/mpdemo/assets"),
    }
    assert fake.argvs() == [[str(py), "-I", "-c", python._ASSETS_SCRIPT]]


@pytest.mark.parametrize("reply", [
    result([], returncode=1, stderr="Traceback: boom"),
    result([], timed_out=True, returncode=None),
    "",
    "not json",
    json.dumps({"mpdemo": "/x"}),
    json.dumps([["mpdemo", 3]]),
])
def test_discover_package_assets_fails_loudly_on_unusable_output(tmp_path, reply):
    py = tmp_path / "python3.15"
    ctx = machine_context(make_profile(tmp_path), runner=FakeRunner(strict=True).on(str(py), reply=reply))
    with pytest.raises(ToolchainError):
        python.discover_package_assets(ctx, py)


def test_discovery_probe_locates_declared_packages_without_importing_them(tmp_path):
    site = tmp_path / "site"
    pkg = site / "demo_assets_pkg"
    (pkg / "assets").mkdir(parents=True)
    (pkg / "__init__.py").write_text("raise RuntimeError('asset discovery must not import packages')\n")
    dist = site / "demo_assets_pkg-0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: demo-assets-pkg\nVersion: 0.1\n")
    (dist / "entry_points.txt").write_text(
        "[mactrl.assets]\ndemo_assets_pkg = demo_assets_pkg\nmissing = not_installed_pkg_x\n"
        "nested = demo_assets_pkg:attr\n"
    )
    seen: list[list[str]] = []

    def runner(argv, **_kw):
        seen.append(list(argv))
        assert argv[1:3] == ["-I", "-c"]
        # Same isolated probe, with the temporary site directory prepended to sys.path.
        probe = f"import sys; sys.path.insert(0, {str(site)!r})\n" + argv[3]
        done = subprocess.run([sys.executable, "-I", "-B", "-c", probe], capture_output=True, timeout=60, check=False)
        return result(argv, stdout=done.stdout, stderr=done.stderr, returncode=done.returncode)

    ctx = machine_context(make_profile(tmp_path), runner=runner)
    found = python.discover_package_assets(ctx, Path(sys.executable))
    assert len(seen) == 1
    assert found["demo_assets_pkg"] == pkg / "assets"
    assert found["not_installed_pkg_x"] is None
    assert found["demo_assets_pkg:attr"] is None


# --- run_phase ordering and uninstall gating ---------------------------------------------------


def test_phase_links_assets_after_interpreter_and_console_scripts_then_prunes(tmp_path, home):
    _interpreter(home, "3.15.2")
    target = _interpreter(home, "3.15.3")
    (target.parent / "democli").write_text("#!/bin/sh\n")
    (target.parent / "democli").chmod(0o755)
    new_assets = _site_assets(home, "3.15.3", "mpdemo")
    local_bin = home / ".local" / "bin"
    state_at_probe: dict[str, bool] = {}

    def probe(argv, _):
        state_at_probe["python3"] = os.readlink(local_bin / "python3") == str(target)
        state_at_probe["console"] = os.readlink(local_bin / "democli") == str(target.parent / "democli")
        return result(argv, stdout=json.dumps([["mpdemo", str(new_assets)]]))

    fake = _phase_fake(target, assets=probe)
    profile = make_profile(tmp_path, packages_dir=_packages(tmp_path))
    outcome = python.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert state_at_probe == {"python3": True, "console": True}
    link = home / ".local" / "share" / "mactrl" / "assets" / "mpdemo"
    assert os.readlink(link) == str(new_assets)
    assert "updated 1 package asset link(s)" in outcome.actions
    argvs = fake.argvs()
    probe_at = argvs.index([str(target), "-I", "-c", python._ASSETS_SCRIPT])
    lsof_at = next(i for i, argv in enumerate(argvs) if argv[0] == python.LSOF)
    uninstall_at = argvs.index([UV, "python", "uninstall", "3.15.2"])
    assert probe_at < lsof_at < uninstall_at

    # A second run on the same interpreter keeps the farm in place without changes.
    again = python.run_phase(profile, dry_run=False, runner=_phase_fake(target, assets=probe))
    assert again.status == "changed", again.message
    assert "updated 0 package asset link(s)" in again.actions
    assert os.readlink(link) == str(new_assets)


@pytest.mark.parametrize("assets", [result([], returncode=1, stderr="boom"), "", "[[1, 2]]"])
def test_phase_asset_discovery_failure_keeps_links_and_every_old_version(tmp_path, home, assets):
    _interpreter(home, "3.15.2")
    target = _interpreter(home, "3.15.3")
    old_assets = _site_assets(home, "3.15.2", "mpdemo")
    root = home / ".local" / "share" / "mactrl" / "assets"
    root.mkdir(parents=True)
    (root / "mpdemo").symlink_to(old_assets)
    fake = _phase_fake(target, assets=assets)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert _uninstalled(fake) == []
    assert not fake.ran(python.LSOF)
    assert any("package asset discovery failed" in w for w in outcome.warnings)
    assert any(w.startswith("kept CPython 3.15.2: package asset discovery failed") for w in outcome.warnings)
    assert os.readlink(root / "mpdemo") == str(old_assets)


@pytest.mark.parametrize("mapped", [True, False])
def test_phase_keeps_a_version_seen_only_as_a_mapped_txt_file(tmp_path, home, mapped):
    _interpreter(home, "3.13.5")
    _interpreter(home, "3.14.9")
    target = _interpreter(home, "3.15.3")
    # The command line names only the stable link; the old extension module shows up only in lsof.
    ps = f"{home}/.local/bin/python3 -B -m mpdemo --watch 1169\n"
    so = (_uv_dir(home) / "cpython-3.14.9-macos-aarch64-none" / "lib" / "python3.14" / "site-packages"
          / "pydantic_core" / "_pydantic_core.cpython-314-darwin.so")
    fake = _phase_fake(target, assets="[]", ps=ps, lsof=_lsof(so) if mapped else _lsof())
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    if mapped:
        assert _uninstalled(fake) == ["3.13.5"]
        assert any("kept CPython 3.14.9: still referenced" in w for w in outcome.warnings)
    else:  # negative control: without the txt record nothing protects 3.14.9
        assert _uninstalled(fake) == ["3.13.5", "3.14.9"]


UNKNOWN_LSOF = {
    "exit-1-empty": result([], returncode=1, stderr="lsof: status error"),
    # lsof can print partial records and still report failure; partial output is not an answer.
    "exit-1-partial": result([], returncode=1, stdout=_lsof(), stderr="lsof: status error"),
    "timed-out": result([], timed_out=True, returncode=None),
    "self-not-listed": "p4000\nftxt\nn/usr/lib/dyld\n",
}


@pytest.mark.parametrize("lsof", UNKNOWN_LSOF.values(), ids=UNKNOWN_LSOF.keys())
def test_phase_unknown_lsof_answer_keeps_all_old_versions(tmp_path, home, lsof):
    _interpreter(home, "3.13.5")
    target = _interpreter(home, "3.15.3")
    fake = _phase_fake(target, assets="[]", lsof=lsof)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert _uninstalled(fake) == []
    assert any(w.startswith("kept CPython 3.13.5: live-process scan failed") for w in outcome.warnings)


def test_phase_dry_run_plans_asset_links_without_probing(tmp_path, home):
    _interpreter(home, "3.15.3")
    fake = FakeRunner(strict=True).on(UV, "python", "list", reply=LIST)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=True, runner=fake)
    root = home / ".local" / "share" / "mactrl" / "assets"
    assert f"link package asset dirs (mactrl.assets) under {root}" in outcome.actions
    assert fake.argvs() == [[UV, "python", "list", "--only-downloads", "--all-versions"]]
    assert not root.exists()


# --- _live_python_versions ----------------------------------------------------------------------


def _ctx(tmp_path: Path, *, ps: str | object, lsof: str | object):
    fake = FakeRunner(strict=True).on("/bin/ps", reply=ps).on(python.LSOF, reply=lsof)
    return machine_context(make_profile(tmp_path), runner=fake), fake


def test_live_versions_detects_a_version_only_through_an_lsof_txt_path(tmp_path, home):
    uv_dir = _uv_dir(home)
    exe = uv_dir / "cpython-3.14.9-macos-aarch64-none" / "bin" / "python3.14"
    ctx, fake = _ctx(tmp_path, ps=f"{home}/.local/bin/python3 -m mpdemo\n", lsof=_lsof(exe))
    assert python._live_python_versions(ctx, uv_dir) == {Version("3.14.9")}
    lsof_argv = next(argv for argv in fake.argvs() if argv[0] == python.LSOF)
    assert lsof_argv == [python.LSOF, "-a", "-u", str(os.getuid()), "-n", "-P", "-d", "txt", "-F", "pin"]


def test_live_versions_still_detects_versioned_paths_in_command_lines(tmp_path, home):
    uv_dir = _uv_dir(home)
    ps = (f"{uv_dir}/cpython-3.13.5-macos-aarch64-none/bin/python3.13 -m mpcanvas.mcp\n"
          f"/bin/ls {uv_dir}/\n"
          f"/bin/cat {uv_dir}/cpython-3.15-macos-aarch64-none/README\n")
    ctx, _ = _ctx(tmp_path, ps=ps, lsof=_lsof())
    assert python._live_python_versions(ctx, uv_dir) == {Version("3.13.5")}


@pytest.mark.parametrize(("ps", "lsof"), [
    (result([], returncode=1), _lsof()),
    *(("", reply) for reply in UNKNOWN_LSOF.values()),
], ids=["ps-failed", *UNKNOWN_LSOF.keys()])
def test_live_versions_raise_when_a_listing_is_unknown(tmp_path, home, ps, lsof):
    ctx, _ = _ctx(tmp_path, ps=ps, lsof=lsof)
    with pytest.raises(ToolchainError):
        python._live_python_versions(ctx, _uv_dir(home))


def test_live_versions_raise_when_lsof_output_hits_the_capture_limit(tmp_path, home, monkeypatch):
    # A silently truncated listing would hide processes listed after the cut.
    full = _lsof()
    monkeypatch.setattr(python, "CAPTURE_LIMIT_BYTES", len(full.encode()))
    ctx, _ = _ctx(tmp_path, ps="", lsof=full)
    with pytest.raises(ToolchainError, match="capture limit"):
        python._live_python_versions(ctx, _uv_dir(home))
    monkeypatch.setattr(python, "CAPTURE_LIMIT_BYTES", len(full.encode()) + 1)
    assert python._live_python_versions(ctx, _uv_dir(home)) == set()
