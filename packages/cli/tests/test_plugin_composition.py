"""Multi-package-manager deduplicated plugin composition and dynamic unload tests."""

from __future__ import annotations

import json
from pathlib import Path
import tomllib

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile, result
from mpcli import brew, inventory
from mpcli.main import app
from mpcli.manifest import active_packages, load_profile
from mpcli.plugins import (
    PluginLoadSpec,
    PluginRequiresSpec,
    merge_python_checks,
    merge_python_overrides,
    merge_python_requirements,
    resolve_profile_plugins,
)
from mpcli.toolchains import python as py_toolchain


def _write_manifest(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def test_python_requirement_and_override_merging_deduplicates_and_guards_conflicts():
    merged = merge_python_requirements(
        ["pkg-a>=1.0", "pkg-b>=2.0", "--find-links /tmp/wheels"],
        ["pkg_a[extra]>=1.2", "pkg-c>=0.5", "pkg-b @ file:///dev/pkg-b", "--find-links /tmp/wheels"],
    )
    assert merged == [
        "pkg-a[extra]>=1.0,>=1.2",
        "pkg-b @ file:///dev/pkg-b",
        "--find-links /tmp/wheels",
        "pkg-c>=0.5",
    ]

    with pytest.raises(ValueError, match="Conflicting direct URLs"):
        merge_python_requirements(
            ["pkg-a @ file:///one"],
            ["pkg-a @ file:///two"],
        )

    # User overrides win per canonical package; plugin overrides deduplicate across plugins.
    ov = merge_python_overrides(
        ["pydantic>=2.14,<3"],
        ["pydantic>=2.13,<3", "mcp>=2.0.0,<3", "mcp>=2.0.0,<3"],
    )
    assert ov == ["pydantic<3,>=2.14", "mcp<3,>=2.0.0"]

    checks = merge_python_checks(
        ["# comment", "import json", "import sys; x = '#kept'"],
        ["import json", "import tomllib"],
    )
    assert checks == ["import json", "import sys; x = '#kept'", "import tomllib"]


def test_executable_sections_keep_manifest_order_and_explicit_overrides(tmp_path, monkeypatch):
    from mpcli import plugins

    def named(name, *words):
        return {"name": name, "argv": ["demo", *words]}

    def keyed(*words):
        return {"argv": ["demo", *words]}

    manifest = _write_manifest(tmp_path / "demo.json", {
        "schema_version": 2, "name": "demo", "vars": {"mode": "manifest"},
        "phases": [named("one", "old"), named("two", "{vars.mode}", "{vars.MODE}")],
        "commands": {"one": keyed("old"), "two": keyed("{vars.mode}")},
        "inventory": [named("one", "old"), named("two", "{vars.mode}")],
    })
    inactive = tmp_path / "inactive.json"
    inactive.write_text("not a manifest")
    profile = make_profile(tmp_path, plugins=[
        PluginLoadSpec.model_validate({
            "manifest": str(manifest), "vars": {"mode": "configured"}, "env": {"MODE": "{vars.mode}"},
            "phases": [named("one", "inline"), named("three")],
            "commands": {"one": keyed("inline"), "three": keyed()},
            "inventory": [named("one", "inline"), named("three")],
        }),
        PluginLoadSpec(name="inactive", manifest=str(inactive), enabled=False),
    ])
    reads = []
    load = plugins.load_plugin_manifest_file

    def record_load(path, **kwargs):
        reads.append(path)
        return load(path, **kwargs)

    monkeypatch.setattr(plugins, "load_plugin_manifest_file", record_load)
    resolved = resolve_profile_plugins(profile)
    assert reads == [manifest]
    assert [phase.name for phase in resolved.phases] == ["one", "two", "three"]
    assert list(resolved.commands) == ["one", "two", "three"]
    assert [row.name for row in resolved.inventory] == ["one", "two", "three"]
    assert resolved.phases[0].argv == resolved.commands["one"].argv == resolved.inventory[0].argv == ["demo", "inline"]
    assert resolved.phases[1].argv == ["demo", "configured", "{vars.MODE}"]
    assert resolved.commands["two"].argv == resolved.inventory[1].argv == ["demo", "configured"]
    assert {"MODE": "configured"} == resolved.phases[0].env == resolved.commands["one"].env


def test_multi_manager_plugin_dedup_and_unload_preserves_user_files(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")

    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text(
        'taps = ["user/tap"]\nformulae = ["btop", "shared-cli"]\ncasks = ["user-app"]\n',
        encoding="utf-8",
    )
    (packages / "python-requirements.txt").write_text("user-lib>=1.0\nshared-py>=1.0\n", encoding="utf-8")
    (packages / "python-overrides.txt").write_text("user-ov>=1,<2\n", encoding="utf-8")
    (packages / "python-import-checks.txt").write_text("import json\n", encoding="utf-8")
    brew_before = (packages / "homebrew.toml").read_bytes()
    req_before = (packages / "python-requirements.txt").read_bytes()
    ov_before = (packages / "python-overrides.txt").read_bytes()
    chk_before = (packages / "python-import-checks.txt").read_bytes()

    tool_a = tmp_path / "bin" / "tool-a"
    tool_b = tmp_path / "bin" / "tool-b"
    tool_a.parent.mkdir()
    for exe in (tool_a, tool_b):
        exe.write_text("#!/bin/sh\n")
        exe.chmod(0o755)

    _write_manifest(
        tmp_path / "plugins" / "alpha.json",
        {
            "schema_version": 1,
            "name": "alpha",
            "package": "alpha_pkg",
            "requires": {
                "brew_taps": ["shared/tap"],
                "brew_formulae": ["shared-cli", "alpha-only", "homebrew/core/shared-dep"],
                "brew_casks": ["homebrew/cask/shared-cask", "alpha-cask"],
                "brew_restart_service": ["alpha-only"],
                "python": ["alpha-dist>=0.1.0", "shared-py[fast]>=1.1"],
                "python_overrides": ["shared-ov>=2,<3"],
                "python_checks": ["import alpha_pkg"],
                "npm": ["shared-npm", "alpha-npm"],
                "cargo": ["shared-crate", "alpha-crate"],
            },
            "phases": [
                {
                    "name": "alpha-sync",
                    "kind": "step",
                    "title": "Alpha sync",
                    "argv": [str(tool_a), "--cfg", "{cfg}", "sync"],
                    "when_installed": str(tool_a),
                    "after": "python",
                    "before": "node",
                }
            ],
            "commands": {
                "alpha": {
                    "argv": [str(tool_a), "--cfg", "{cfg}"],
                    "when_installed": str(tool_a),
                    "description": "Alpha CLI",
                }
            },
            "inventory": [
                {
                    "name": "alpha-inv",
                    "argv": [str(tool_a), "inventory", "--json"],
                    "when_installed": str(tool_a),
                }
            ],
        },
    )
    _write_manifest(
        tmp_path / "plugins" / "beta.json",
        {
            "schema_version": 1,
            "name": "beta",
            "package": "beta_pkg",
            "requires": {
                "brew_taps": ["shared/tap", "beta/tap"],
                "brew_formulae": ["shared-dep", "beta-only"],
                "brew_casks": ["shared-cask", "beta-cask"],
                "python": ["beta-dist>=0.1.0", "shared-py>=1.0"],
                "python_overrides": ["shared-ov>=2,<3", "beta-ov>=3,<4"],
                "python_checks": ["import alpha_pkg", "import beta_pkg"],
                "npm": ["shared-npm", "beta-npm"],
                "cargo": ["shared-crate", "beta-crate"],
            },
            "phases": [
                {
                    "name": "beta-check",
                    "kind": "check",
                    "description": "Beta probe",
                    "argv": [str(tool_b), "check"],
                    "when_installed": str(tool_b),
                    "after": "tmux",
                    "before": "host",
                }
            ],
            "commands": {
                "beta": {
                    "argv": [str(tool_b)],
                    "when_installed": str(tool_b),
                    "description": "Beta CLI",
                }
            },
        },
    )

    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        f"""
state_dir: "{tmp_path / 'state'}"
cache_dir: "{tmp_path / 'cache'}"
enabled_modules: [mod-a, mod-b]
machine:
  packages_dir: ./packages
packages:
  npm: [user-npm]
  cargo: [user-crate]
plugins:
  - manifest: ./plugins/alpha.json
    module: mod-a
    vars:
      cfg: "{{profile_dir}}/alpha.yaml"
    env:
      ALPHA_ENV: "{{state_dir}}/alpha"
    python_source: "file:///dev/alpha-dist"
  - manifest: ./plugins/beta.json
    module: mod-b
""",
        encoding="utf-8",
    )

    profile = load_profile(profile_path)
    resolved = resolve_profile_plugins(profile)
    assert [p.name for p in resolved.plugins if p.active] == ["alpha", "beta"]
    # Multi-manager dedup across alpha + beta
    assert resolved.requires.brew_taps == ["shared/tap", "beta/tap"]
    assert resolved.requires.brew_formulae == ["shared-cli", "alpha-only", "shared-dep", "beta-only"]
    assert resolved.requires.brew_casks == ["shared-cask", "alpha-cask", "beta-cask"]
    assert resolved.requires.npm == ["shared-npm", "alpha-npm", "beta-npm"]
    assert resolved.requires.cargo == ["shared-crate", "alpha-crate", "beta-crate"]
    assert resolved.requires.python == [
        "alpha-dist @ file:///dev/alpha-dist",
        "shared-py[fast]>=1.0,>=1.1",
        "beta-dist>=0.1.0",
    ]
    assert resolved.requires.python_overrides == ["shared-ov<3,>=2", "beta-ov<4,>=3"]
    assert resolved.requires.python_checks == ["import alpha_pkg", "import beta_pkg"]
    assert resolved.sources_by_item["brew/formula"]["shared-dep"] == ("alpha", "beta")
    assert resolved.sources_by_item["brew/cask"]["shared-cask"] == ("alpha", "beta")
    assert resolved.sources_by_item["python"]["shared-py"] == ("alpha", "beta")

    # Phase kind alias `"check"` normalizes to `"probe"`, vars and env expanded.
    by_phase = {spec.name: spec for spec in resolved.phases}
    assert by_phase["alpha-sync"].argv == [str(tool_a), "--cfg", "{profile_dir}/alpha.yaml", "sync"]
    assert by_phase["alpha-sync"].env == {"ALPHA_ENV": "{state_dir}/alpha"}
    assert by_phase["beta-check"].kind == "probe"

    # active_packages deduplicates across user + active plugins for npm, cargo, brew.
    assert active_packages(profile, "npm") == ["user-npm", "shared-npm", "alpha-npm", "beta-npm"]
    assert active_packages(profile, "cargo") == ["user-crate", "shared-crate", "alpha-crate", "beta-crate"]
    assert active_packages(profile, "brew") == ["btop", "shared-cli", "alpha-only", "shared-dep", "beta-only"]

    # Brew upgrade renders ONE deduplicated staging Brewfile without mutating homebrew.toml!
    captured_brewfiles: list[str] = []

    def capture_bundle(argv, _):
        bf = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--file="))
        if argv[2] == "install":
            captured_brewfiles.append(Path(bf).read_text(encoding="utf-8"))
        return result(argv)

    fake_brew = FakeRunner().on("/fake/brew", "bundle", reply=capture_bundle).on("/fake/brew")
    brew_out = brew.run_upgrade_phase(profile, dry_run=False, runner=fake_brew)
    assert brew_out.status == "changed", brew_out.message
    bf_lines = [line for line in captured_brewfiles[0].splitlines() if line]
    assert bf_lines.count('brew "shared-cli"') == 1
    assert bf_lines.count('brew "shared-dep"') == 1
    assert bf_lines.count('cask "shared-cask"') == 1
    assert 'brew "alpha-only", restart_service: :changed' in bf_lines
    assert 'brew "beta-only"' in bf_lines
    assert 'cask "beta-cask"' in bf_lines
    assert 'homebrew/cask/' not in captured_brewfiles[0]

    # Python phase compiles merged staging reqs + overrides + checks without touching user files!
    uv = "/fake/uv"
    target = home / ".local" / "share" / "uv" / "python" / "cpython-3.15.2-macos-aarch64-none" / "bin" / "python3.15"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: uv if name == "uv" else None)
    monkeypatch.setattr("mpcli.toolchains.python.find_tool", lambda ctx, name, *extra: uv if name == "uv" else None)

    seen_reqs: list[str] = []
    seen_ovs: list[str] = []

    def capture_compile(argv, _):
        seen_reqs.append(Path(argv[3]).read_text(encoding="utf-8"))
        seen_ovs.append(Path(argv[argv.index("--overrides") + 1]).read_text(encoding="utf-8"))
        Path(argv[argv.index("-o") + 1]).write_text("alpha-dist==0.1.0\n", encoding="utf-8")
        return result(argv)

    fake_py = (
        FakeRunner()
        .on(uv, "python", "list", reply="cpython-3.15.2-macos-aarch64-none\n")
        .on(uv, "python", "find", reply=str(target) + "\n")
        .on(uv, "pip", "compile", reply=capture_compile)
        .on(str(target), reply=result([]))
        .on(uv)
    )
    py_out = py_toolchain.run_phase(profile, dry_run=False, runner=fake_py)
    assert py_out.status == "changed", py_out.message
    assert "alpha-dist @ file:///dev/alpha-dist" in seen_reqs[0]
    assert "shared-py[fast]>=1.0,>=1.1" in seen_reqs[0]
    assert seen_reqs[0].count("shared-py") == 1
    assert "beta-dist>=0.1.0" in seen_reqs[0]
    assert "user-ov<2,>=1" in seen_ovs[0] and "shared-ov<3,>=2" in seen_ovs[0] and "beta-ov<4,>=3" in seen_ovs[0]
    ran_checks = [argv[2] for argv in fake_py.argvs() if argv[:2] == [str(target), "-c"]]
    assert ran_checks == ["import json", "import alpha_pkg", "import beta_pkg"]

    # CRITICAL INVARIANT: base user files were NEVER mutated!
    assert (packages / "homebrew.toml").read_bytes() == brew_before
    assert (packages / "python-requirements.txt").read_bytes() == req_before
    assert (packages / "python-overrides.txt").read_bytes() == ov_before
    assert (packages / "python-import-checks.txt").read_bytes() == chk_before

    # CLI introspection: `plugin list --json`, `phases --json`, `list --json`
    res_plug = CliRunner().invoke(app, ["plugin", "list", "--profile", str(profile_path), "--json"])
    assert res_plug.exit_code == 0, res_plug.output
    plug_data = json.loads(res_plug.output)
    assert [p["name"] for p in plug_data["plugins"]] == ["alpha", "beta"]
    assert plug_data["sources_by_item"]["brew/formula"]["shared-dep"] == ["alpha", "beta"]

    res_phases = CliRunner().invoke(app, ["phases", "--profile", str(profile_path), "--json"])
    assert res_phases.exit_code == 0
    phase_rows = {row["name"]: row for row in json.loads(res_phases.output)}
    assert phase_rows["alpha-sync"]["source"] == "plugin:alpha"
    assert phase_rows["beta-check"]["source"] == "plugin:beta"

    # Now UNLOAD `beta` (disable module `mod-b`): beta's exclusive deps vanish while shared deps stay!
    unloaded = profile.model_copy(update={"enabled_modules": ["mod-a"]})
    resolved_after = resolve_profile_plugins(unloaded)
    assert [p.name for p in resolved_after.plugins if p.active] == ["alpha"]
    assert "beta-only" not in resolved_after.requires.brew_formulae
    assert "beta-cask" not in resolved_after.requires.brew_casks
    assert "beta/tap" not in resolved_after.requires.brew_taps
    assert "beta-dist>=0.1.0" not in resolved_after.requires.python
    assert "beta-ov<4,>=3" not in resolved_after.requires.python_overrides
    assert "import beta_pkg" not in resolved_after.requires.python_checks
    assert "beta-npm" not in active_packages(unloaded, "npm")
    assert "beta-crate" not in active_packages(unloaded, "cargo")
    # Shared dependencies still retained by `alpha` and user!
    assert "shared-dep" in resolved_after.requires.brew_formulae
    assert "shared-cask" in resolved_after.requires.brew_casks
    assert "shared/tap" in resolved_after.requires.brew_taps
    assert "shared-npm" in active_packages(unloaded, "npm")
    assert "shared-crate" in active_packages(unloaded, "cargo")
    assert "beta" not in resolved_after.commands and "alpha" in resolved_after.commands

    # Inventory shows plugin attribution AND marks removed beta-only items as pending_deletion!
    inv_fake = (
        FakeRunner()
        .on("/fake/brew", "list", "--formula", "--installed-on-request", reply="btop\nshared-cli\nalpha-only\nshared-dep\nbeta-only\n")
        .on("/fake/brew", "list", "--formula", "--installed-as-dependency", reply="")
        .on("/fake/brew", "list", "--cask", reply="user-app\nshared-cask\nalpha-cask\nbeta-cask\n")
        .on("/fake/brew", "tap", reply="user/tap\nshared/tap\nbeta/tap\n")
        .on("/fake/brew", "deps", reply="")
        .on(str(tool_a), "inventory", "--json", reply=json.dumps({"selected": {"alpha/item": ["one"]}}))
    )
    monkeypatch.setattr(inventory.shutil, "which", lambda name, path=None: None)
    inv = inventory.collect_inventory(unloaded, runner=inv_fake)
    assert "beta-only" in inv.pending["brew/formula"]
    assert "beta-cask" in inv.pending["brew/cask"]
    assert "beta/tap" in inv.pending["brew/tap"]
    assert "shared-dep" in inv.selected["brew/formula"] and "shared-dep" not in inv.pending["brew/formula"]
    assert inv.plugin_sources["brew/formula"]["shared-dep"] == ["alpha"]
    rendered = inventory.render_inventory(inv)
    assert "=== Contributed by plugins" in rendered and "shared-dep (alpha)" in rendered


def test_brew_prune_leaves_cli_supports_dry_run_and_drop_plugin_duplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text(
        'formulae = ["btop", "libdep", "plugin-tool"]\ncasks = ["user-cask", "plugin-cask"]\n',
        encoding="utf-8",
    )
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        f"""
state_dir: "{tmp_path / 'state'}"
cache_dir: "{tmp_path / 'cache'}"
machine:
  packages_dir: ./packages
plugins:
  - name: helper
    requires:
      brew_formulae: [plugin-tool]
      brew_casks: [plugin-cask]
""",
        encoding="utf-8",
    )
    fake = (
        FakeRunner()
        .on("/fake/brew", "list", "--formula", "--full-name", "-1", reply="btop\nlibdep\nplugin-tool\n")
        .on("/fake/brew", "leaves", reply="btop\nplugin-tool\n")
    )
    res_dry = CliRunner().invoke(app, ["brew-prune-leaves", "--profile", str(profile_path), "--json"], obj=fake)
    assert res_dry.exit_code == 0, res_dry.output
    data_dry = json.loads(res_dry.output)
    assert data_dry["transitive_formulae"] == ["libdep"]
    assert data_dry["duplicated_by_plugins"]["formulae"] == ["plugin-tool"]
    assert data_dry["duplicated_by_plugins"]["casks"] == ["plugin-cask"]
    assert data_dry["applied"] is False

    # --apply without --drop-plugin-duplicates drops ONLY transitive deps, preserving user-pinned plugin-tool.
    res_apply = CliRunner().invoke(
        app, ["brew-prune-leaves", "--profile", str(profile_path), "--apply", "--json"], obj=fake
    )
    assert res_apply.exit_code == 0
    assert tomllib.loads((packages / "homebrew.toml").read_text())["formulae"] == ["btop", "plugin-tool"]

    # --apply --drop-plugin-duplicates also removes entries owned by active plugins.
    res_drop = CliRunner().invoke(
        app,
        ["brew-prune-leaves", "--profile", str(profile_path), "--apply", "--drop-plugin-duplicates", "--json"],
        obj=fake,
    )
    assert res_drop.exit_code == 0
    stored = tomllib.loads((packages / "homebrew.toml").read_text())
    assert stored["formulae"] == ["btop"] and stored["casks"] == ["user-cask"]


def test_brew_prune_leaves_preserves_installed_on_request_and_reports_required_by(tmp_path, monkeypatch):
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text(
        'formulae = ["btop", "libdep", "uv", "niuyuanzhao/locachy/locachy-macos-sender"]\n'
        'casks = ["niuyuanzhao/locachy/locachy-virtual-hid"]\n',
        encoding="utf-8",
    )
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        f'state_dir: "{tmp_path / "state"}"\ncache_dir: "{tmp_path / "cache"}"\nmachine:\n  packages_dir: ./packages\n',
        encoding="utf-8",
    )
    brew_info = json.dumps({
        "formulae": [
            {"name": "mactrl", "full_name": "niuyuanzhao/mactrl/mactrl", "dependencies": ["uv"]},
            {"name": "btop", "full_name": "btop", "dependencies": ["libdep"]},
        ],
        "casks": [
            {
                "token": "locachy-virtual-hid",
                "full_token": "niuyuanzhao/locachy/locachy-virtual-hid",
                "depends_on": {"formula": ["niuyuanzhao/locachy/locachy-macos-sender"]},
            }
        ],
    })
    fake = (
        FakeRunner()
        .on(
            "/fake/brew", "list", "--formula", "--full-name", "-1",
            reply="btop\nlibdep\nuv\nniuyuanzhao/locachy/locachy-macos-sender\n",
        )
        .on(
            "/fake/brew", "list", "--formula", "--installed-on-request", "--full-name", "-1",
            reply="btop\nuv\nniuyuanzhao/locachy/locachy-macos-sender\n",
        )
        .on("/fake/brew", "leaves", reply="btop\n")
        .on("/fake/brew", "info", "--installed", "--json=v2", reply=brew_info)
    )
    res_apply = CliRunner().invoke(
        app, ["brew", "prune-leaves", "--profile", str(profile_path), "--apply", "--json"], obj=fake
    )
    assert res_apply.exit_code == 0, res_apply.output
    data = json.loads(res_apply.output)
    assert data["transitive_formulae"] == ["libdep"]
    assert data["covered_by_dependents"] == ["uv", "niuyuanzhao/locachy/locachy-macos-sender"]
    assert data["required_by"]["uv"] == ["niuyuanzhao/mactrl/mactrl"]
    assert data["required_by"]["niuyuanzhao/locachy/locachy-macos-sender"] == [
        "cask:niuyuanzhao/locachy/locachy-virtual-hid"
    ]
    assert tomllib.loads((packages / "homebrew.toml").read_text())["formulae"] == [
        "btop", "uv", "niuyuanzhao/locachy/locachy-macos-sender"
    ]

    # Passing --strict-leaves prunes covered_by_dependents too.
    res_strict = CliRunner().invoke(
        app, ["brew", "prune-leaves", "--profile", str(profile_path), "--apply", "--strict-leaves", "--json"], obj=fake
    )
    assert res_strict.exit_code == 0, res_strict.output
    assert tomllib.loads((packages / "homebrew.toml").read_text())["formulae"] == ["btop"]
