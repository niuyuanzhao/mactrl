"""Python, Node, and Rust toolchain phase tests with fake uv/fnm/rustup and a temp HOME."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

from machine_fakes import FakeRunner, make_profile, result
from mpcli.toolchains import node, python, rust

UV, FNM, RUSTUP = "/fake/uv", "/fake/fnm", "/fake/rustup"
LIST = "cpython-3.15.2-macos-aarch64-none <download available>\ncpython-3.16.0a1-macos-aarch64-none\n" \
       "cpython-3.14.9-macos-aarch64-none\ncpython-3.15.2+freethreaded-macos-aarch64-none\n"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("MACTRL_OFFLINE", raising=False)
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    tools = {"uv": UV, "fnm": FNM, "rustup": RUSTUP}
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: tools.get(name))
    monkeypatch.setattr("mpcli.toolchains.python.find_tool", lambda ctx, name, *extra: tools.get(name))
    monkeypatch.setattr("mpcli.toolchains.rust.find_tool", lambda ctx, name, *extra: tools.get(name))
    return home


def _packages(tmp_path, checks="import json\n# comment\nimport sys; x = '#kept'\n"):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "python-requirements.txt").write_text("textual\ncairosvg>=2\n")
    (packages / "python-overrides.txt").write_text("pydantic>=2\n")
    (packages / "python-import-checks.txt").write_text(checks)
    return packages


def _interpreter(home: Path, version: str) -> Path:
    bin_dir = home / ".local" / "share" / "uv" / "python" / f"cpython-{version}-macos-aarch64-none" / "bin"
    bin_dir.mkdir(parents=True)
    exe = bin_dir / "python3.15"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


def _uv(home, target, *, check_fails=False, clean_reply=0):
    def find(argv, _):
        return result(argv, stdout=str(target) + "\n")

    def check(argv, _):
        return result(argv, returncode=1, stderr="ModuleNotFoundError: textual") if check_fails else result(argv)

    # `-I` is the package asset probe (no assets declared); `lsof` lists this process and nothing else.
    return (FakeRunner().on(UV, "python", "list", reply=LIST).on(UV, "python", "find", reply=find)
            .on(str(target), "-I", reply="[]").on(str(target), reply=check)
            .on(python.LSOF, reply=f"p{os.getpid()}\n")
            .on(UV, "cache", "clean", "--quiet", reply=clean_reply).on(UV))


def _pip_cache(home: Path) -> Path:
    cache = home / ("Library/Caches/pip" if sys.platform == "darwin" else ".cache/pip")
    (cache / "http-v2").mkdir(parents=True)
    (cache / "http-v2" / "response").touch()
    return cache


def test_python_rolls_syncs_checks_links_then_prunes_and_cleans(tmp_path, home):
    _interpreter(home, "3.14.9")
    target = _interpreter(home, "3.15.2")
    pip_cache = _pip_cache(home)
    (pip_cache / "not-pip-owned").touch()
    site_packages = target.parent.parent / "lib/python3.15/site-packages/pip"
    site_packages.mkdir(parents=True)
    (pip_cache / "wheels").symlink_to(site_packages, target_is_directory=True)
    # Real uv also creates minor-series symlinks (e.g. cpython-3.15-macos-aarch64-none -> 3.15.2);
    # installed_stable_versions must ignore symlinks and 2-part aliases so `uv python uninstall 3.15`
    # never deletes the just-installed 3.15.2 interpreter.
    uv_py_dir = home / ".local" / "share" / "uv" / "python"
    (uv_py_dir / "cpython-3.15-macos-aarch64-none").symlink_to(target.parent.parent)
    (uv_py_dir / "cpython-3.14-macos-aarch64-none").symlink_to(uv_py_dir / "cpython-3.14.9-macos-aarch64-none")
    (target.parent / "textual").write_text("#!/bin/sh\n")
    (target.parent / "textual").chmod(0o755)
    def clean(argv, _):
        assert os.readlink(home / ".local" / "bin" / "python") == str(target)
        assert os.readlink(home / ".local" / "bin" / "python3") == str(target)
        assert os.readlink(home / ".local" / "bin" / "textual") == str(target.parent / "textual")
        return result(argv)

    fake = _uv(home, target, clean_reply=clean)
    profile = make_profile(tmp_path, packages_dir=_packages(tmp_path))
    outcome = python.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert "cleaned uv cache" in outcome.actions
    assert f"cleaned pip cache in {pip_cache}" in outcome.actions
    assert not (pip_cache / "http-v2").exists()
    assert (pip_cache / "not-pip-owned").is_file() and site_packages.is_dir() and target.is_file()
    order = [argv[1:3] for argv in fake.argvs() if argv[0] == UV]
    assert order == [["python", "list"], ["python", "install"], ["python", "find"], ["pip", "compile"],
                     ["pip", "sync"], ["python", "uninstall"], ["cache", "clean"]]
    assert [UV, "python", "uninstall", "3.14.9"] in fake.argvs()
    assert not any(argv[:3] == [UV, "python", "uninstall"] and argv[3] == "3.15" for argv in fake.argvs())
    assert fake.argvs()[-1] == [UV, "cache", "clean", "--quiet"]
    compile_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "compile"])
    assert "--overrides" in compile_argv
    assert compile_argv[compile_argv.index("--python") + 1] == str(target)
    checks = [argv[2] for argv in fake.argvs()[:-1] if argv[:2] == [str(target), "-c"]]
    assert checks == ["import json", "import sys; x = '#kept'"]


def test_python_refuses_to_downgrade(tmp_path, home):
    _interpreter(home, "3.17.0")
    fake = FakeRunner().on(UV, "python", "list", reply=LIST)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "failed" and "Downgrade refused" in outcome.message
    assert not fake.ran(UV, "python", "install")


def test_python_import_check_failure_fails_and_keeps_old_versions(tmp_path, home):
    _interpreter(home, "3.14.9")
    target = _interpreter(home, "3.15.2")
    pip_cache = _pip_cache(home)
    fake = _uv(home, target, check_fails=True)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "failed" and "Import checks failed" in outcome.message
    assert not fake.ran(UV, "python", "uninstall")
    assert not fake.ran(UV, "cache")
    assert (pip_cache / "http-v2" / "response").is_file()


def test_python_missing_overrides_fails_loudly(tmp_path, home):
    packages = _packages(tmp_path)
    (packages / "python-overrides.txt").unlink()
    fake = FakeRunner(strict=True)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake)
    assert outcome.status == "failed" and "python-overrides.txt" in outcome.message and fake.calls == []


def test_console_script_links_respect_shadowing_and_ownership(tmp_path):
    root = tmp_path / "uv"
    managed = root / "cpython-3.15.2" / "bin"
    managed.mkdir(parents=True)
    for name in ("own", "shadowed", "foreign"):
        (managed / name).write_text("#!/bin/sh\n")
        (managed / name).chmod(0o755)
    user_bin = tmp_path / "bin"
    user_bin.mkdir()
    (user_bin / "foreign").write_text("user file")
    other = tmp_path / "other"
    other.mkdir()
    (other / "shadowed").write_text("x")
    stale = user_bin / "stale"
    stale.symlink_to(root / "cpython-3.14" / "bin" / "stale")
    manifest = tmp_path / "manifest.txt"
    manifest.write_text("stale\nforeign\n")
    linked, removed = python.link_console_scripts(managed, user_bin, manifest, uv_root=root, search_dirs=[other])
    assert linked == ["own"] and removed == ["stale"]
    assert (user_bin / "foreign").read_text() == "user file" and not stale.is_symlink()
    assert manifest.read_text() == "own\n"


def test_stable_cpython_parsing_skips_prereleases_and_variants():
    assert [str(v) for v in python.downloadable_stable_versions(LIST)] == ["3.14.9", "3.15.2"]
    assert python.parse_stable_cpython("cpython-3.15-macos-aarch64-none") is None


def test_fnm_and_npm_outputs_parse():
    lts, versions = node.parse_fnm_list("* v22.11.0 default\n* v24.2.0 lts-latest\n* system\n")
    assert lts == "v24.2.0" and versions == ["v22.11.0", "v24.2.0"]
    rows = node.parse_npm_outdated("/p/lib/node_modules/@a/b:@a/b@2.0.0:@a/b@1.0.0:@a/b@2.0.0:global\n"
                                   "/p/x:x@1:x@1:x@1:global\n")
    assert rows == [("@a/b", "1.0.0", "2.0.0"), ("x", "1", "1")]


def _npm_prefix(home: Path, *names: str) -> Path:
    modules = home / ".local" / "share" / "node" / "npm-global" / "lib" / "node_modules"
    for name in names:
        (modules / name).mkdir(parents=True)
        (modules / name / "package.json").write_text(json.dumps({"name": name}))
    return modules


def test_npm_sync_installs_prunes_and_upgrades_declared_only(tmp_path, home):
    _npm_prefix(home, "extra", "pake-cli")
    npm = str(home / ".local" / "bin" / "npm")
    outdated = "/p/pake-cli:pake-cli@3:pake-cli@2:pake-cli@3:global\n/p/extra:extra@2:extra@1:extra@2:global\n"
    fake = FakeRunner().on(npm, "--prefix", str(home / ".local/share/node/npm-global"), "outdated",
                           reply=result([], returncode=1, stdout=outdated)).on(npm)
    ctx = node.machine_context(make_profile(tmp_path), runner=fake)
    actions, warnings = [], []
    node.sync_npm_globals(ctx, ["pake-cli", "new-tool"], actions, warnings)
    verbs = [argv[3:] for argv in fake.argvs()]
    assert verbs == [["install", "-g", "new-tool"], ["uninstall", "-g", "extra"], ["outdated", "-g", "--parseable"],
                     ["install", "-g", "pake-cli@latest"]]


def test_npm_sync_never_prunes_with_an_empty_declaration(tmp_path, home):
    _npm_prefix(home, "pake-cli")
    fake = FakeRunner()
    ctx = node.machine_context(make_profile(tmp_path), runner=fake)
    actions, warnings = [], []
    node.sync_npm_globals(ctx, [], actions, warnings)
    assert not any("uninstall" in argv for argv in fake.argvs()) and warnings


def _node_lts(home: Path) -> Path:
    install = home / ".local" / "share" / "node" / "node-versions" / "v24.2.0" / "installation" / "bin"
    install.mkdir(parents=True)
    for name in ("node", "npm", "npx"):
        (install / name).write_text("#!/bin/sh\n")
        (install / name).chmod(0o755)
    return install


def test_node_phase_links_lts_binaries_and_prunes_other_versions(tmp_path, home):
    install = _node_lts(home)
    modules = _npm_prefix(home, "keep")
    fake = FakeRunner().on(FNM, "list", reply="* v22.1.0\n* v24.2.0 lts-latest\n").on(FNM)
    profile = make_profile(tmp_path, packages={"npm": []})
    outcome = node.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert os.readlink(home / ".local" / "bin" / "npm") == str(install / "npm")
    assert [FNM, "uninstall", "v22.1.0"] in fake.argvs()
    assert fake.calls[0].env["FNM_DIR"] == str(home / ".local" / "share" / "node")
    assert fake.argvs()[-1] == [str(home / ".local/bin/npm"), "--prefix", str(modules.parent.parent),
                               "cache", "clean", "--force"]
    assert "cleaned npm cache" in outcome.actions and (modules / "keep/package.json").is_file()


@pytest.mark.parametrize("mode", ["dry-run", "offline-arg", "offline-env", "sync-failure", "partial-failure",
                                  "cleanup-failure", "spawn-error"])
def test_node_cleanup_guards_and_nonfatal_errors(tmp_path, home, monkeypatch, mode):
    _node_lts(home)
    npm = str(home / ".local/bin/npm")
    prefix = str(home / ".local/share/node/npm-global")
    fake = FakeRunner().on(FNM, "list", reply="* v24.2.0 lts-latest\n")
    if mode == "offline-env":
        monkeypatch.setenv("MACTRL_OFFLINE", "1")
    elif mode == "sync-failure":
        fake.on(FNM, "install", reply=1)
    elif mode == "partial-failure":
        fake.on(npm, "--prefix", prefix, "outdated", reply=result([], returncode=1, stderr="network unavailable"))

    def fail_clean(argv, _):
        if mode == "spawn-error":
            raise FileNotFoundError("npm unavailable")
        return result(argv, returncode=1, stderr="npm unavailable")

    fake.on(npm, "--prefix", prefix, "cache", "clean", reply=fail_clean)
    outcome = node.run_phase(make_profile(tmp_path), dry_run=mode == "dry-run", runner=fake,
                             offline=True if mode == "offline-arg" else None)
    assert outcome.failed == (mode == "sync-failure")
    assert "cleaned npm cache" not in outcome.actions
    attempted = mode in {"cleanup-failure", "spawn-error"}
    assert fake.ran(npm, "--prefix", prefix, "cache", "clean") is attempted
    assert any("could not clean npm cache" in w and "npm unavailable" in w for w in outcome.warnings) is attempted


_CARGO_DOWNLOADS = ("registry/cache", "registry/src", "git/checkouts", "git/db")


def test_rust_phase_updates_stable_and_syncs_crates_under_the_managed_root(tmp_path, home, monkeypatch):
    shims = tmp_path / "rustup-bin"
    shims.mkdir()
    for name in rust.SHIMS:
        (shims / name).write_text("#!/bin/sh\n")
        (shims / name).chmod(0o755)
    monkeypatch.setattr(rust, "_rustup_bin_dir", lambda ctx: shims)
    cargo = home / ".local" / "bin" / "cargo"
    cargo_root = home / ".local" / "share" / "rust" / "cargo"
    installed = (cargo_root / "bin/ripgrep", cargo_root / "registry/index/metadata",
                 cargo_root.parent / "rustup/toolchains/stable/bin/rustc", home / ".cargo/registry/src/keep")
    for file in installed + tuple(cargo_root / path / "cache-item" for path in _CARGO_DOWNLOADS):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.touch()
    listing = "old-tool v1.0.0:\n    old-tool\n"
    fake = FakeRunner().on(str(cargo), "install", "--root", str(cargo_root), "--list", reply=listing).on(RUSTUP)
    profile = make_profile(tmp_path, packages={"cargo": ["ripgrep"]})
    outcome = rust.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert os.readlink(cargo) == str(shims / "cargo")
    assert [RUSTUP, "update", "stable"] in fake.argvs()
    assert [str(cargo), "install", "--root", str(cargo_root), "ripgrep"] in fake.argvs()
    assert [str(cargo), "uninstall", "--root", str(cargo_root), "old-tool"] in fake.argvs()
    env = fake.calls[0].env
    assert env["CARGO_HOME"] == str(cargo_root) and env["RUSTUP_HOME"].endswith(".local/share/rust/rustup")
    assert all(f"cleaned Cargo cache {path}" in outcome.actions for path in _CARGO_DOWNLOADS)
    assert all(not (cargo_root / path).exists() for path in _CARGO_DOWNLOADS)
    assert all(path.is_file() for path in installed)


@pytest.mark.parametrize("mode", ["dry-run", "offline-arg", "offline-env", "sync-failure", "cleanup-failure",
                                  "symlink", "lock-contention"])
def test_cargo_cleanup_guards_and_nonfatal_errors(tmp_path, home, monkeypatch, mode):
    cargo_root = home / ".local/share/rust/cargo"
    cache = cargo_root / "registry/cache"
    if mode == "symlink":
        outside = tmp_path / "outside"
        (outside / "cache").mkdir(parents=True)
        cargo_root.mkdir(parents=True)
        (cargo_root / "registry").symlink_to(outside, target_is_directory=True)
    else:
        cache.mkdir(parents=True)
    (cache / "keep").touch()
    if mode == "offline-env":
        monkeypatch.setenv("MACTRL_OFFLINE", "1")
    if mode == "cleanup-failure":
        def fail_clean(path):
            raise PermissionError("cache unavailable")

        monkeypatch.setattr(rust, "remove_path_safe", fail_clean)
    fake = FakeRunner().on(RUSTUP, "update", reply=1 if mode == "sync-failure" else 0)

    def sync():
        return rust.run_phase(make_profile(tmp_path), dry_run=mode == "dry-run", runner=fake,
                              offline=True if mode == "offline-arg" else None)

    if mode == "lock-contention":
        with rust.file_lock(cargo_root / ".package-cache-mutate"):
            outcome = sync()
    else:
        outcome = sync()
    assert outcome.failed == (mode == "sync-failure")
    assert (cache / "keep").is_file()
    assert not any("cleaned Cargo cache" in action for action in outcome.actions)
    assert any("could not clean Cargo cache" in w for w in outcome.warnings) is (
        mode in {"cleanup-failure", "symlink", "lock-contention"}
    )


def test_python_inventory_uses_overrides_without_downloading(tmp_path, home):
    packages = _packages(tmp_path)

    def compile_lock(argv, info):
        assert info["env"] == {"UV_PYTHON_DOWNLOADS": "never"} and "--overrides" in argv
        Path(argv[argv.index("-o") + 1]).write_text("textual==1.0\n    # via -r req\nrich==13 ; python_version>'3'\n")
        return result(argv)

    fake = FakeRunner().on(UV, "pip", "compile", reply=compile_lock).on("/usr/bin/python3", reply="[]")
    ctx = python.machine_context(make_profile(tmp_path, packages_dir=packages), runner=fake)
    selected, installed, keep = python.python_inventory(ctx)
    assert selected == {"textual", "cairosvg"} and keep == {"textual", "rich"}


def test_python_keeps_existing_symlinks_on_compile_sync_or_import_check_failure(tmp_path, home):
    """D-12: ~/.local/bin/python{,3} stay pointing at the old interpreter until compile, sync, and import checks pass."""
    old_py = _interpreter(home, "3.14.9")
    new_py = _interpreter(home, "3.15.2")
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    (local_bin / "python").symlink_to(old_py)
    (local_bin / "python3").symlink_to(old_py)

    packages = _packages(tmp_path)
    # Failure in uv pip compile leaves old symlinks untouched.
    fake_compile = (
        FakeRunner()
        .on(UV, "python", "list", reply=LIST)
        .on(UV, "python", "find", reply=str(new_py) + "\n")
        .on(UV, "pip", "compile", reply=1)
        .on(UV)
    )
    out1 = python.run_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake_compile)
    assert out1.status == "failed"
    assert os.readlink(local_bin / "python") == str(old_py)
    assert os.readlink(local_bin / "python3") == str(old_py)

    # Failure in import checks ALSO leaves old symlinks untouched.
    fake_checks = _uv(home, new_py, check_fails=True)
    out2 = python.run_phase(make_profile(tmp_path, packages_dir=packages), dry_run=False, runner=fake_checks)
    assert out2.status == "failed" and "Import checks failed" in out2.message
    assert os.readlink(local_bin / "python") == str(old_py)
    assert os.readlink(local_bin / "python3") == str(old_py)


def test_python_defers_uninstall_of_previous_active_and_live_referenced_versions(tmp_path, home):
    """D-09: never uninstall the version just switched away from in the same sync or any version used by a live process."""
    old_active = _interpreter(home, "3.14.9")
    live_older = _interpreter(home, "3.13.5")
    unused_older = _interpreter(home, "3.12.8")
    new_py = _interpreter(home, "3.15.2")
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    (local_bin / "python").symlink_to(old_active)
    (local_bin / "python3").symlink_to(old_active)

    fake = (
        _uv(home, new_py)
        .on("/bin/ps", reply=f"{live_older} -m mpcanvas.mcp\n")
    )
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert os.readlink(local_bin / "python3") == str(new_py)
    uninstalled = [argv[3] for argv in fake.argvs() if argv[:3] == [UV, "python", "uninstall"]]
    assert uninstalled == ["3.12.8"]
    assert "3.14.9" not in uninstalled
    assert "3.13.5" not in uninstalled
    assert any("deferred uninstall of previous CPython 3.14.9" in w for w in outcome.warnings)
    assert any("kept CPython 3.13.5" in w for w in outcome.warnings)


def test_python_offline_uses_installed_cpython_without_remote_list_or_cache_clean(tmp_path, home):
    """D-13: offline mode skips `uv python list --only-downloads` and passes `--offline` without `uv cache clean`."""
    installed_py = _interpreter(home, "3.15.2")
    pip_cache = _pip_cache(home)
    fake = (
        FakeRunner(strict=True)
        .on(UV, "python", "find", reply=str(installed_py) + "\n")
        .on(UV, "pip", "compile", reply=0)
        .on(UV, "pip", "sync", reply=0)
        .on(str(installed_py), reply=0)
    )
    outcome = python.run_phase(
        make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake, offline=True
    )
    assert outcome.status == "changed", outcome.message
    assert not fake.ran(UV, "python", "list")
    assert not fake.ran(UV, "python", "install")
    assert not fake.ran(UV, "cache")
    assert not any("cache" in action for action in outcome.actions)
    assert (pip_cache / "http-v2" / "response").is_file()
    compile_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "compile"])
    sync_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "sync"])
    assert "--offline" in compile_argv and "--offline" in sync_argv


@pytest.mark.parametrize("spawn_error", [False, True])
def test_python_cache_clean_failure_warns_after_sync(tmp_path, home, spawn_error):
    target = _interpreter(home, "3.15.2")

    def fail_clean(argv, _):
        if spawn_error:
            raise FileNotFoundError("uv unavailable")
        return result(argv, returncode=1, stderr="cache unavailable")

    fake = _uv(home, target, clean_reply=fail_clean)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake)
    assert outcome.status == "changed" and outcome.exit_code == 0
    assert "cleaned uv cache" not in outcome.actions
    detail = "uv unavailable" if spawn_error else "cache unavailable"
    assert any("could not clean uv cache" in warning and detail in warning for warning in outcome.warnings)
    assert os.readlink(home / ".local" / "bin" / "python3") == str(target)


def test_python_online_can_skip_cache_clean(tmp_path, home):
    target = _interpreter(home, "3.15.2")
    pip_cache = _pip_cache(home)
    fake = _uv(home, target)
    outcome = python.run_phase(
        make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False, runner=fake, prune_cache=False,
    )
    assert outcome.status == "changed" and fake.ran(UV, "pip", "sync")
    assert not fake.ran(UV, "cache")
    assert not any("cache" in action for action in outcome.actions)
    assert (pip_cache / "http-v2" / "response").is_file()


def test_python_xdg_pip_cache_failure_warns_without_failing_sync(tmp_path, home, monkeypatch):
    xdg = tmp_path / "cache-root"
    monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
    for name in ("http-v2", "wheels"):
        (xdg / "pip" / name).mkdir(parents=True)
    target = _interpreter(home, "3.15.2")
    original = python.remove_path_safe

    def cleanup(path):
        if path.name == "http-v2":
            raise PermissionError("pip cache unavailable")
        return original(path)

    monkeypatch.setattr(python, "remove_path_safe", cleanup)
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False,
                               runner=_uv(home, target))
    assert outcome.status == "changed" and "cleaned uv cache" in outcome.actions
    assert any("could not clean pip cache" in w and "pip cache unavailable" in w for w in outcome.warnings)
    assert (xdg / "pip/http-v2").is_dir() and not (xdg / "pip/wheels").exists()


def test_python_never_treats_site_packages_as_pip_cache(tmp_path, home, monkeypatch):
    target = _interpreter(home, "3.15.2")
    site_packages = target.parent.parent / "lib/python3.15/site-packages"
    (site_packages / "pip/wheels").mkdir(parents=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(site_packages))
    outcome = python.run_phase(make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=False,
                               runner=_uv(home, target))
    assert outcome.status == "changed" and (site_packages / "pip/wheels").is_dir()
    assert any("unsafe cache path" in w for w in outcome.warnings)


@pytest.mark.parametrize(("offline", "prune_cache", "planned"), [(False, True, True), (True, True, False), (False, False, False)])
def test_python_dry_run_only_plans_enabled_online_cache_clean(tmp_path, home, offline, prune_cache, planned):
    _interpreter(home, "3.15.2")
    pip_cache = _pip_cache(home)
    fake = FakeRunner(strict=True).on(UV, "python", "list", reply=LIST)
    outcome = python.run_phase(
        make_profile(tmp_path, packages_dir=_packages(tmp_path)), dry_run=True, runner=fake,
        offline=offline, prune_cache=prune_cache,
    )
    assert outcome.status == "changed"
    assert ("clean uv cache" in outcome.actions) is planned
    assert (f"clean pip cache in {pip_cache}" in outcome.actions) is planned
    assert (pip_cache / "http-v2" / "response").is_file()
    assert not fake.ran(UV, "cache")
    assert not (home / ".local" / "bin").exists()


def _make_mactrl_source_tree(root: Path, *, with_plugin: bool = False) -> Path:
    for subdir, dist_name, extra_block in (
        ("core", "mactrl-core", '[project.optional-dependencies]\nyaml-roundtrip = ["ruamel.yaml>=0.18"]\n'),
        ("host", "mactrl-host", ""),
        ("cli", "mactrl", ""),
    ):
        pkg = root / "packages" / subdir
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "pyproject.toml").write_text(
            f'[project]\nname = "{dist_name}"\nversion = "0.2.0"\n{extra_block}',
            encoding="utf-8",
        )
    if with_plugin:
        plug = root / "packages" / "demo"
        plug.mkdir(parents=True, exist_ok=True)
        (plug / "pyproject.toml").write_text(
            '[project]\nname = "mactrl-demo"\nversion = "0.2.0"\ndependencies = ["mactrl-core>=0.2.0,<0.3.0"]\n',
            encoding="utf-8",
        )
        (plug / "mactrl-plugin.yaml").write_text(
            "schema_version: 2\nname: mactrl-demo\nrequires:\n  python: ['mactrl-demo>=0.2.0']\n",
            encoding="utf-8",
        )
    return root


def test_sync_python_preserves_mactrl_core_host_cli_from_cached_monorepo_without_url_conflict(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sync-python always injects mactrl-core[yaml-roundtrip], mactrl-host, and mactrl into the single uv Python."""
    from mpcli.plugins import PluginLoadSpec

    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    monkeypatch.delenv("MACTRL_HOMEBREW_SRC", raising=False)
    target = _interpreter(home, "3.15.2")
    packages = _packages(tmp_path)
    cache_dir = tmp_path / "cache"
    monorepo = _make_mactrl_source_tree(cache_dir / "plugins" / "niuyuanzhao__mactrl", with_plugin=True)

    captured_reqs: list[str] = []

    def capture_compile(argv, _):
        captured_reqs.append(Path(argv[3]).read_text(encoding="utf-8"))
        Path(argv[argv.index("-o") + 1]).write_text("mactrl==0.2.0\n", encoding="utf-8")
        return result(argv)

    fake = (
        FakeRunner()
        .on(UV, "python", "list", reply=LIST)
        .on(UV, "python", "find", reply=str(target) + "\n")
        .on(UV, "pip", "compile", reply=capture_compile)
        .on(str(target), reply=0)
        .on(UV)
    )
    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(name="mactrl-demo", source="github:niuyuanzhao/mactrl@main#packages/demo", module="core")],
    )
    outcome = python.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    assert len(captured_reqs) == 1
    req_lines = captured_reqs[0].splitlines()
    assert f"mactrl-core[yaml-roundtrip] @ file://{(monorepo / 'packages' / 'core').resolve()}" in req_lines
    assert f"mactrl-host @ file://{(monorepo / 'packages' / 'host').resolve()}" in req_lines
    assert f"mactrl @ file://{(monorepo / 'packages' / 'cli').resolve()}" in req_lines
    assert f"mactrl-demo @ file://{(monorepo / 'packages' / 'demo').resolve()}" in req_lines
    # Exact-sync deduplicates mactrl-core cleanly (plugin's bare mactrl-core + yaml-roundtrip extra merged into one line).
    assert sum(1 for line in req_lines if line.startswith("mactrl-core")) == 1

    compile_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "compile"])
    sync_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "sync"])
    for pkg in ("mactrl-core", "mactrl-host", "mactrl"):
        assert ["--refresh-package", pkg] in [compile_argv[i:i + 2] for i in range(len(compile_argv) - 1)]
        assert ["--reinstall-package", pkg] in [sync_argv[i:i + 2] for i in range(len(sync_argv) - 1)]


def test_sync_python_and_inventory_fall_back_to_homebrew_src_when_no_monorepo_cached(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a cached monorepo checkout, sync-python & python_inventory resolve mactrl packages from MACTRL_HOMEBREW_SRC."""
    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    hb_src = _make_mactrl_source_tree(tmp_path / "opt" / "mactrl" / "libexec" / "src")
    monkeypatch.setenv("MACTRL_HOMEBREW_SRC", str(hb_src))
    target = _interpreter(home, "3.15.2")
    packages = _packages(tmp_path)

    captured_reqs: list[str] = []

    def capture_compile(argv, _):
        captured_reqs.append(Path(argv[3]).read_text(encoding="utf-8"))
        Path(argv[argv.index("-o") + 1]).write_text(
            "textual==1.0\ncairosvg==2.7\nmactrl-core==0.2.0\nmactrl-host==0.2.0\nmactrl==0.2.0\nruamel-yaml==0.19.1\n",
            encoding="utf-8",
        )
        return result(argv)

    fake = (
        FakeRunner()
        .on(UV, "python", "list", reply=LIST)
        .on(UV, "python", "find", reply=str(target) + "\n")
        .on(UV, "pip", "compile", reply=capture_compile)
        .on(str(target), reply=0)
        .on(UV)
    )
    profile = make_profile(tmp_path, packages_dir=packages)
    outcome = python.run_phase(profile, dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    req_lines = captured_reqs[0].splitlines()
    assert f"mactrl-core[yaml-roundtrip] @ file://{(hb_src / 'packages' / 'core').resolve()}" in req_lines
    assert f"mactrl-host @ file://{(hb_src / 'packages' / 'host').resolve()}" in req_lines
    assert f"mactrl @ file://{(hb_src / 'packages' / 'cli').resolve()}" in req_lines

    inv_fake = (
        FakeRunner()
        .on(UV, "pip", "compile", reply=capture_compile)
        .on(
            str(home / ".local" / "bin" / "python3"),
            reply=json.dumps([
                {"name": "textual", "requires": []},
                {"name": "mactrl", "requires": ["mactrl-core[yaml-roundtrip]", "mactrl-host"]},
                {"name": "mactrl-host", "requires": ["mactrl-core"]},
                {"name": "mactrl-core", "requires": ["ruamel.yaml"]},
                {"name": "ruamel.yaml", "requires": []},
            ]),
        )
    )
    ctx = python.machine_context(profile, runner=inv_fake)
    selected, installed, keep = python.python_inventory(ctx, profile=profile)
    assert selected == {"textual", "cairosvg"}
    assert {"mactrl", "mactrl-host", "mactrl-core", "ruamel-yaml"} <= keep
    assert not (installed - keep)


def test_sync_python_direct_url_reinstall_is_idempotent_and_rebuilds_only_changed_packages(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only changed local file:// packages (or interpreter rolls) get --reinstall-package / --refresh-package."""
    from mpcli.plugins import PluginLoadSpec

    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    monkeypatch.delenv("MACTRL_HOMEBREW_SRC", raising=False)
    target = _interpreter(home, "3.15.2")
    packages = _packages(tmp_path)
    cache_dir = tmp_path / "cache"
    monorepo = _make_mactrl_source_tree(cache_dir / "plugins" / "niuyuanzhao__mactrl", with_plugin=True)
    profile = make_profile(
        tmp_path,
        packages_dir=packages,
        enabled_modules=["core"],
        plugins=[PluginLoadSpec(name="mactrl-demo", source="github:niuyuanzhao/mactrl@main#packages/demo", module="core")],
    )

    def _run_once(py_target: Path, list_reply: str, *, check_rc: int = 0):
        fake = (
            FakeRunner()
            .on(UV, "python", "list", reply=list_reply)
            .on(UV, "python", "find", reply=str(py_target) + "\n")
            .on(str(py_target), reply=check_rc)
            .on(UV)
        )
        outcome = python.run_phase(profile, dry_run=False, runner=fake)
        compile_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "compile"])
        sync_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "sync"])
        reinstalled = [sync_argv[i + 1] for i in range(len(sync_argv) - 1) if sync_argv[i] == "--reinstall-package"]
        refreshed = [compile_argv[i + 1] for i in range(len(compile_argv) - 1) if compile_argv[i] == "--refresh-package"]
        return outcome, refreshed, reinstalled

    # Run 1 (no state yet): all 4 local file:// packages are refreshed & reinstalled.
    r1, ref1, rein1 = _run_once(target, LIST)
    assert r1.status == "changed", r1.message
    assert set(rein1) == {"mactrl-core", "mactrl-host", "mactrl", "mactrl-demo"}
    assert set(ref1) == set(rein1)

    # Run 2 (nothing changed): ZERO --refresh-package and ZERO --reinstall-package flags.
    r2, ref2, rein2 = _run_once(target, LIST)
    assert r2.status == "changed", r2.message
    assert ref2 == [] and rein2 == []

    # Run 3 (edit only packages/demo, but import checks fail): demo is rebuilt, state is NOT updated.
    (monorepo / "packages" / "demo" / "extra.py").write_text("X = 1\n", encoding="utf-8")
    r3_fail, ref3_fail, rein3_fail = _run_once(target, LIST, check_rc=1)
    assert r3_fail.status == "failed"
    assert ref3_fail == ["mactrl-demo"] and rein3_fail == ["mactrl-demo"]

    # Run 3b (checks pass now): still rebuilds ONLY mactrl-demo and persists its new fingerprint.
    r3_ok, ref3_ok, rein3_ok = _run_once(target, LIST, check_rc=0)
    assert r3_ok.status == "changed", r3_ok.message
    assert ref3_ok == ["mactrl-demo"] and rein3_ok == ["mactrl-demo"]

    # Run 3c (unchanged again): back to ZERO rebuilds.
    r3_clean, ref3_clean, rein3_clean = _run_once(target, LIST)
    assert r3_clean.status == "changed", r3_clean.message
    assert ref3_clean == [] and rein3_clean == []

    # Run 4 (CPython rolls 3.15.2 -> 3.15.3): all 4 local packages reinstall into the new interpreter.
    target_new = _interpreter(home, "3.15.3")
    list_new = LIST + "cpython-3.15.3-macos-aarch64-none <download available>\n"
    r4, ref4, rein4 = _run_once(target_new, list_new)
    assert r4.status == "changed", r4.message
    assert set(rein4) == {"mactrl-core", "mactrl-host", "mactrl", "mactrl-demo"}
    assert set(ref4) == set(rein4)



