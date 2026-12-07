"""Re-audit fixes: legacy state import, console-script takeover, brew passthrough, single package lists."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile, result
from mpcli import brew, migrate, shell
from mpcli.main import app, run_doctor, run_plan
from mpcli.manifest import PackageListAdapter, active_packages, build_adapters, load_profile
from mpcli.toolchains import node, python


def _profile_file(tmp_path, **fields):
    path = tmp_path / "machine.json"
    path.write_text(json.dumps({"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"), **fields}))
    return path


def test_console_scripts_repoint_only_manifest_owned_links_and_leave_unlisted_uv_links_alone(tmp_path):
    root = tmp_path / "uv" / "python"
    old_bin, new_bin = root / "cpython-3.14.9" / "bin", root / "cpython-3.15.2" / "bin"
    for directory in (old_bin, new_bin):
        directory.mkdir(parents=True)
        for name in ("jupyter", "custom-uv"):
            (directory / name).write_text("#!/bin/sh\n")
            (directory / name).chmod(0o755)
    user_bin = tmp_path / "bin"
    user_bin.mkdir()
    (user_bin / "jupyter").symlink_to(old_bin / "jupyter")
    (user_bin / "custom-uv").symlink_to(old_bin / "custom-uv")
    manifest = tmp_path / "state" / "python-console-scripts.txt"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("jupyter\n")
    linked, removed = python.link_console_scripts(new_bin, user_bin, manifest, uv_root=root, search_dirs=[])
    assert linked == ["jupyter"] and removed == []
    assert os.readlink(user_bin / "jupyter") == str(new_bin / "jupyter")
    # Pre-existing symlink under uv_root not listed in the manifest is preserved untouched.
    assert os.readlink(user_bin / "custom-uv") == str(old_bin / "custom-uv")


def test_legacy_console_manifest_is_merged_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    legacy = tmp_path / "home" / ".local" / "share" / "macosconfigs"
    legacy.mkdir(parents=True)
    (legacy / "python-console-scripts.txt").write_text("jupyter\nhf\n")
    state = tmp_path / "state" / "machine"
    state.mkdir(parents=True)
    (state / "python-console-scripts.txt").write_text("hf\nipython\n")
    profile = make_profile(tmp_path)
    dry = migrate.migrate_legacy_state(profile, dry_run=True)
    assert dry.actions == ("console-script manifest: add jupyter",)
    assert (state / "python-console-scripts.txt").read_text() == "hf\nipython\n"
    migrate.migrate_legacy_state(profile, dry_run=False)
    assert (state / "python-console-scripts.txt").read_text() == "hf\nipython\njupyter\n"
    assert (legacy / "python-console-scripts.txt").read_text() == "jupyter\nhf\n"
    assert migrate.migrate_legacy_state(profile, dry_run=False).actions[:1] == ()


@pytest.mark.parametrize("argv", [["doctor"], ["outdated", "--json"]])
def test_non_legacy_words_go_to_brew(argv, monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    fake = FakeRunner().on("/fake/brew")
    outcome = CliRunner().invoke(app, ["update", *argv], obj=fake)
    assert outcome.exit_code == 0 and fake.argvs() == [["/fake/brew", *argv]]


def test_brew_list_still_means_the_managed_inventory_and_ignores_brew_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: None)
    path = _profile_file(tmp_path)
    outcome = CliRunner().invoke(app, ["update", "list", "--cask"], env={"MACCTL_PROFILE": str(path)})
    assert outcome.exit_code == 0 and "=== Selected" in outcome.output and "ignored --cask" in outcome.output


def test_signal_killed_brew_exits_128_plus_signal(monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    fake = FakeRunner().on("/fake/brew", reply=result([], returncode=-2))
    assert CliRunner().invoke(app, ["update", "upgrade"], obj=fake).exit_code == 130


def test_passthrough_installs_homebrew_when_missing(monkeypatch, tmp_path):
    found = iter([None, "/fake/brew"])
    monkeypatch.setattr(brew, "find_brew", lambda: next(found))
    fake = FakeRunner().on("/usr/bin/curl").on("/bin/bash").on("/fake/brew")
    assert brew.passthrough(["config"], runner=fake) == 0
    assert [argv[0] for argv in fake.argvs()] == ["/usr/bin/curl", "/bin/bash", "/fake/brew"]


def test_failed_tool_completion_keeps_the_last_good_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text("#!/bin/sh\n")
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("MACCTL_PROFILE", str(tmp_path / "p.yaml"))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    profile = make_profile(tmp_path, shell_dir=shell_dir)
    good = FakeRunner().on(str(bin_dir / "docker"), reply="#compdef docker\n")
    shell.run_zsh_phase(profile, dry_run=False, runner=good)
    bad = FakeRunner().on(str(bin_dir / "docker"), reply=result([], returncode=1))
    outcome = shell.run_zsh_phase(profile, dry_run=False, runner=bad)
    completion = tmp_path / "state" / "machine" / "shell" / "completions" / "_docker"
    assert completion.read_text() == "#compdef docker\n" and outcome.warnings


def test_symlinked_zshrc_is_written_through(tmp_path, monkeypatch):
    home = tmp_path / "home"
    dotfiles = tmp_path / "dotfiles"
    home.mkdir()
    dotfiles.mkdir()
    (dotfiles / "zshrc").write_text("old\n")
    (home / ".zshrc").symlink_to(dotfiles / "zshrc")
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("MACCTL_PROFILE", str(tmp_path / "p.yaml"))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    profile = make_profile(tmp_path, shell_dir=shell_dir)
    shell.run_zsh_phase(profile, dry_run=False, runner=FakeRunner())
    content = (dotfiles / "zshrc").read_text()
    assert (home / ".zshrc").is_symlink() and "mactrl loader" in content and "old\n" in content
    assert shell.run_zsh_phase(profile, dry_run=False, runner=FakeRunner()).status == "ok"


def test_cargo_adapter_uses_the_rust_phase_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = []

    def runner(argv):
        seen.append(list(argv))
        return result(argv, stdout="ripgrep v14.0.0:\n    rg\n")

    PackageListAdapter("cargo", runner=runner, managed_packages=["ripgrep"]).inspect()
    rust = tmp_path / ".local" / "share" / "rust"
    assert seen == [["/usr/bin/env", f"CARGO_HOME={rust / 'cargo'}", f"RUSTUP_HOME={rust / 'rustup'}",
                     str(tmp_path / ".local" / "bin" / "cargo"), "install", "--root", str(rust / "cargo"), "--list"]]


def test_homebrew_declaration_is_the_single_brew_list(tmp_path):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text('formulae = ["jq", "librime"]\ncasks = ["viewer"]\n')
    path = _profile_file(tmp_path, machine={"packages_dir": "packages"}, enabled_modules=[],
                         package_modules={"brew:librime": "rime"})
    profile = load_profile(path)
    assert active_packages(profile, "brew") == ["jq"]
    assert [items[0].id for adapter, items in build_adapters(profile) if adapter.name == "packages:brew"] == ["jq"]
    findings = {f["check"]: f for f in run_doctor(path)["findings"]}
    assert "packages:brew" not in findings
    both = _profile_file(tmp_path, machine={"packages_dir": "packages"}, packages={"brew": ["jq"]})
    assert run_doctor(both)["ok"] is False


def test_node_inventory_survives_one_malformed_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    modules = tmp_path / ".local" / "share" / "node" / "npm-global" / "lib" / "node_modules"
    for name, body in (("good", '{"name": "good"}'), ("broken", "not json")):
        (modules / name).mkdir(parents=True)
        (modules / name / "package.json").write_text(body)
    ctx = node.machine_context(make_profile(tmp_path), runner=FakeRunner(strict=True))
    assert node.installed_globals(ctx) == {"good", "broken"}
    assert node.parse_npm_ls("/p/lib\n/p/lib/node_modules/@a/b\n/p/lib/node_modules/c\n") == {"@a/b", "c"}


def test_standalone_cleanups_exit_zero_even_when_they_fail(tmp_path, monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    path = _profile_file(tmp_path)
    fake = FakeRunner().on("/fake/brew", "--prefix", reply=str(tmp_path)).on(
        "/fake/brew", "info", reply=result([], returncode=1))
    (tmp_path / "Caskroom").mkdir()
    outcome = CliRunner().invoke(app, ["prune-cask-installers", "--profile", str(path)], obj=fake)
    assert outcome.exit_code == 0 and "failed" in outcome.output


def test_unquarantine_scan_skips_unreadable_directories(tmp_path):
    from mpcli.quarantine import cask_quarantine_targets

    caskroom = tmp_path / "Caskroom"
    (caskroom / "ok" / "1.0").mkdir(parents=True)
    locked = caskroom / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        assert cask_quarantine_targets(caskroom) == [caskroom / "ok" / "1.0"]
    finally:
        locked.chmod(0o755)


def test_plan_stays_read_only_with_a_homebrew_declaration(tmp_path, monkeypatch):
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text('formulae = ["jq"]\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    path = _profile_file(tmp_path, machine={"packages_dir": "packages"})
    fake = FakeRunner(strict=True).on("brew", "list", reply="jq\n")
    assert run_plan(path, runner=fake)["has_changes"] is False


def test_completion_data_uses_external_command_completion_argv(tmp_path):
    tool = tmp_path / "ext-cli"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    path = _profile_file(
        tmp_path,
        external_commands={"ext": {"argv": [str(tool)], "completion_argv": [str(tool), "completions"]}},
    )
    fake = FakeRunner().on(str(tool), "completions", reply="build\nup\nlogs\nunlock\n")
    outcome = CliRunner().invoke(app, ["completion-data", "ext"], env={"MACCTL_PROFILE": str(path)}, obj=fake)
    assert outcome.exit_code == 0 and {"build", "up", "logs", "unlock"} <= set(outcome.output.split())
