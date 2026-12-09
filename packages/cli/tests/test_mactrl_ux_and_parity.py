"""End-to-end unit tests for MaCtrl UX, self-pinning, single-source plugins, templates, and shell safety."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest
from typer.testing import CliRunner

from machine_fakes import FakeRunner, make_profile, result
from mpcli import brew, phases, plugins, shell
from mpcli.installers import hammerspoon
from mpcli.main import app, run_doctor, run_services_phase
from mpcli.manifest import load_profile
from mpcli.toolchains import python as py_toolchain
from mphost import phase as host_phase


def test_self_pin_prevents_mactrl_uninstall(tmp_path: Path) -> None:
    cellar = tmp_path / "Cellar" / "mactrl" / "0.1.0"
    py = cellar / "libexec" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\n")
    (cellar / "INSTALL_RECEIPT.json").write_text(json.dumps({"source": {"tap": "acme/mactrl"}}))
    tap, formula = brew.detect_self_homebrew_pin(py)
    assert (tap, formula) == ("acme/mactrl", "acme/mactrl/mactrl")

    user_decl = brew.HomebrewDeclaration(formulae=["jq"])
    merged = brew.merge_brew_declaration(user_decl, None, self_pins=(tap, formula))
    assert "acme/mactrl" in merged.taps
    assert "acme/mactrl/mactrl" in merged.formulae
    rendered = merged.render_brewfile()
    assert 'tap "acme/mactrl"' in rendered
    assert 'brew "acme/mactrl/mactrl"' in rendered


def test_merge_brew_declaration_honors_package_modules(tmp_path: Path) -> None:
    packages = tmp_path / "packages"
    packages.mkdir()
    (packages / "homebrew.toml").write_text('formulae = ["jq", "librime"]\n')
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "machine": {"packages_dir": "packages"},
        "enabled_modules": [],
        "package_modules": {"brew:librime": "rime"},
    }))
    profile = load_profile(profile_path)
    merged = brew.merge_brew_declaration(
        brew.HomebrewDeclaration(formulae=["jq", "librime"]),
        None,
        profile=profile,
    )
    assert merged.formulae == ["jq"]


def test_single_source_path_github_pypi_plugins_never_crash_disabled_or_uncached(tmp_path: Path) -> None:
    local_plugin = tmp_path / "demo-plugin"
    local_plugin.mkdir()
    (local_plugin / "mactrl-plugin.yaml").write_text(
        "schema_version: 1\n"
        "name: demo-plugin\n"
        "requires:\n"
        "  brew_formulae: [jq]\n"
        "  python: ['demo-plugin>=0.1.0']\n"
        "phases:\n"
        "  - name: demo-sync\n"
        "    argv: [/bin/true]\n"
        "    after: python\n"
    )
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        f'state_dir: "{tmp_path / "state"}"\n'
        f'cache_dir: "{tmp_path / "cache"}"\n'
        "enabled_modules: [core]\n"
        "plugins:\n"
        "  - source: path:demo-plugin\n"
        "    module: core\n"
        "  - source: path:/nonexistent/disabled-plugin\n"
        "    module: disabled-mod\n"
        "  - source: github:acme/remote-tool@main\n"
        "    module: core\n"
        "  - source: pypi:nonexistent-example-pkg>=0.1.0\n"
        "    module: core\n"
    )
    profile = load_profile(profile_path)
    resolved = plugins.resolve_profile_plugins(profile)
    by_name = {item.name: item for item in resolved.plugins}
    assert by_name["demo-plugin"].status == "active"
    assert by_name["demo-plugin"].plugin_dir == str(local_plugin.resolve())
    assert f"demo-plugin @ file://{local_plugin.resolve()}" in resolved.requires.python
    assert by_name["disabled-plugin"].active is False
    assert by_name["disabled-plugin"].status == "inactive"
    assert by_name["remote-tool"].status == "uncached"
    assert "remote-tool @ git+https://github.com/acme/remote-tool.git@main" in resolved.requires.python
    assert by_name["nonexistent-example-pkg"].status == "uncached"
    assert "nonexistent-example-pkg>=0.1.0" in resolved.requires.python

    # Doctor also succeeds cleanly without crashing on uncached remote plugins.
    doc = run_doctor(profile_path)
    assert doc["ok"] is True


def test_plugins_fetch_splices_newly_fetched_phases_in_same_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        f'state_dir: "{tmp_path / "state"}"\n'
        f'cache_dir: "{tmp_path / "cache"}"\n'
        "enabled_modules: [core]\n"
        "plugins:\n"
        "  - source: github:acme/fresh-tool@main\n"
        "    module: core\n"
    )
    profile = load_profile(profile_path)
    checkout = tmp_path / "cache" / "plugins" / "acme__fresh-tool"
    ran_tool: list[list[str]] = []

    def fake_clone(argv, _):
        dest = Path(argv[-1])
        dest.mkdir(parents=True, exist_ok=True)
        (dest / ".git").mkdir()
        (dest / "mactrl-plugin.yaml").write_text(
            "schema_version: 1\n"
            "name: fresh-tool\n"
            "phases:\n"
            "  - name: fresh-step\n"
            "    argv: [/bin/echo, ok]\n"
            "    after: plugins-fetch\n"
            "    dry_run_args: []\n"
            "    json_args: []\n"
        )
        return result(argv)

    def fake_echo(argv, _):
        ran_tool.append(list(argv))
        return result(argv, stdout='{"status": "ok"}\n')

    fake = FakeRunner().on("git", "clone", reply=fake_clone).on("/bin/echo", reply=fake_echo)
    monkeypatch.setattr(phases, "PHASES", (
        phases.PhaseSpec("plugins-fetch", "mpcli.plugins:run_fetch_plugins_phase", "gate"),
    ))
    monkeypatch.setattr(phases, "PHASE_NAMES", frozenset({"plugins-fetch"}))
    report = phases.run_sync(profile, dry_run=False, runner=fake)
    assert [r.name for r in report.results] == ["plugins-fetch", "fresh-step"]
    assert report.exit_code == 0 and ran_tool == [["/bin/echo", "ok"]]


def test_plugin_cli_add_disable_enable_remove_and_mactrl_init(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    init_res = CliRunner().invoke(app, ["init", "--dir", str(cfg_dir), "--json"])
    assert init_res.exit_code == 0
    profile_path = Path(json.loads(init_res.output)["profile"])
    assert profile_path.is_file() and (cfg_dir / "packages" / "homebrew.toml").is_file()
    assert run_doctor(profile_path)["ok"] is True

    add_res = CliRunner().invoke(app, ["plugin", "add", "--profile", str(profile_path), "github:acme/tool@v1", "--json"])
    assert add_res.exit_code == 0 and json.loads(add_res.output)["name"] == "tool"

    dis_res = CliRunner().invoke(app, ["plugin", "disable", "--profile", str(profile_path), "tool", "--json"])
    assert dis_res.exit_code == 0 and json.loads(dis_res.output)["enabled"] is False

    en_res = CliRunner().invoke(app, ["plugin", "enable", "--profile", str(profile_path), "tool", "--json"])
    assert en_res.exit_code == 0 and json.loads(en_res.output)["enabled"] is True

    rm_res = CliRunner().invoke(app, ["plugin", "remove", "--profile", str(profile_path), "tool", "--json"])
    assert rm_res.exit_code == 0 and json.loads(rm_res.output)["action"] == "removed"


def test_update_flags_route_to_sync_and_run_accepts_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = tmp_path / "ext"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    profile_path = tmp_path / "profile.json"
    profile_path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "external_commands": {
            "docker": {
                "argv": [str(tool)],
                "subcommand_completion_argv": {"up": [str(tool), "stacks"]},
            }
        },
    }))
    fake = FakeRunner().on(str(tool), "stacks", reply="gateway\nbifrost\n").on(str(tool))

    # `mactrl update --dry-run --only plugins-fetch` routes to sync, NEVER brew!
    res_sync = CliRunner().invoke(
        app,
        ["update", "--dry-run", "--only", "plugins-fetch", "--json"],
        env={"MACTRL_PROFILE": str(profile_path)},
        obj=fake,
    )
    assert res_sync.exit_code == 0
    assert json.loads(res_sync.output)["results"][0]["name"] == "plugins-fetch"

    # `mactrl run --profile <p> docker up gateway` works cleanly!
    res_run = CliRunner().invoke(app, ["run", "--profile", str(profile_path), "docker", "up", "gateway"], obj=fake)
    assert res_run.exit_code == 0
    assert [str(tool), "up", "gateway"] in fake.argvs()

    # 3rd-arg completion data (`docker:up`) queries subcommand_completion_argv!
    res_comp = CliRunner().invoke(
        app,
        ["completion-data", "docker:up"],
        env={"MACTRL_PROFILE": str(profile_path)},
        obj=fake,
    )
    assert res_comp.exit_code == 0 and res_comp.output.split() == ["gateway", "bifrost"]


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh is required")
def test_env_zsh_brew_wrapper_only_intercepts_leaf_mutations_and_fences_preserve_user_rc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zshrc").write_text("# user custom line\nexport USER_KEPT=1\n# >>> macos-platform loader >>>\nold\n# <<< macos-platform loader <<<\n")
    (home / ".zshenv").write_text("# user env line\n")
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\n")
    profile_file = tmp_path / "profile.yaml"
    profile_file.write_text("state_dir: x\n")

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    (fake_bin / "brew").write_text('#!/bin/sh\necho "REAL_BREW:$*"\n')
    (fake_bin / "brew").chmod(0o755)
    (fake_bin / "mactrl").write_text('#!/bin/sh\necho "MACTRL:$*"\n')
    (fake_bin / "mactrl").chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_file))
    monkeypatch.setattr("mpcli.brew.find_brew", lambda: None)
    monkeypatch.setattr("mpcli.brew.default_brew_prefix", lambda: fake_bin.parent)

    shell.run_zsh_phase(make_profile(tmp_path, shell_dir=shell_dir), dry_run=False, runner=FakeRunner(strict=True))
    zshrc_text = (home / ".zshrc").read_text()
    assert "# user custom line" in zshrc_text and "export USER_KEPT=1" in zshrc_text
    assert "macos-platform loader" not in zshrc_text and "# >>> mactrl loader >>>" in zshrc_text
    assert "# user env line" in (home / ".zshenv").read_text()

    probe = subprocess.run(
        ["/bin/zsh", "-c", f'path=({fake_bin} $path); brew list --cask; brew --version; brew install jq; update --dry-run'],
        env={"HOME": str(home), "PATH": f"{fake_bin}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.splitlines() == [
        "REAL_BREW:list --cask",
        "REAL_BREW:--version",
        "MACTRL:brew install jq",
        "MACTRL:update --dry-run",
    ]


def test_hammerspoon_stages_to_stable_state_dir_and_preserves_user_lua(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / ".hammerspoon").mkdir(parents=True)
    (home / ".hammerspoon" / "init.lua").write_text("-- my custom lua\nprint('hi')\n")
    monkeypatch.setenv("HOME", str(home))
    profile = make_profile(tmp_path)
    outcome = hammerspoon.run_hammerspoon_phase(profile, dry_run=False)
    assert outcome.status == "changed"
    staged = tmp_path / "state" / "machine" / "hammerspoon" / "init.lua"
    assert staged.is_file()
    loader = (home / ".hammerspoon" / "init.lua").read_text()
    assert "-- my custom lua" in loader and str(staged) in loader
    assert "Cellar" not in loader


def test_service_and_host_templates_expand_and_services_phase_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "host.yaml").write_text(
        'anchor:\n'
        '  app_path: "{home}/Applications/Workspace Host.app"\n'
        '  executable_name: workspace-host\n'
        'ssh:\n'
        '  config: ~/.ssh/config\n'
        '  include_glob: "{host_dir}/ssh_config.d/*.conf"\n'
    )
    profile_path = tmp_path / "profiles" / "machine.yaml"
    profile_path.parent.mkdir()
    profile_path.write_text(
        f'state_dir: "{tmp_path / "state"}"\n'
        f'cache_dir: "{tmp_path / "cache"}"\n'
        "machine:\n"
        "  host_dir: ../host\n"
        "services:\n"
        "  - label: org.example.agent\n"
        "    program_arguments:\n"
        '      - "{local_bin}/python3"\n'
        '      - "--cfg={profile_dir}/../host/host.yaml"\n'
        '    plist_dir: "{home}/Library/LaunchAgents"\n'
    )
    loaded = load_profile(profile_path)
    assert loaded.services[0].program_arguments[0] == f"{home}/.local/bin/python3"
    assert loaded.services[0].plist_dir == f"{home}/Library/LaunchAgents"
    assert loaded.host.anchor.app_path == f"{home}/Applications/Workspace Host.app"
    assert loaded.host.ssh is not None and loaded.host.ssh.include_glob == f"{host_dir}/ssh_config.d/*.conf"
    assert run_doctor(profile_path)["ok"] is True

    fake = FakeRunner().on("/bin/launchctl", "print", reply=result([], returncode=113, stderr="Could not find service"))
    svc_res = run_services_phase(loaded, dry_run=True, runner=fake)
    assert svc_res.status == "changed" and any("add gui service org.example.agent" in a for a in svc_res.actions)


def test_tmux_phase_strips_retired_markers_even_without_config_path(tmp_path: Path) -> None:
    rc = tmp_path / ".tmux.conf"
    rc.write_text(
        "# >>> MacOSConfigs tmux >>>\nset -g mouse on\n# <<< MacOSConfigs tmux <<<\n"
        "# user line\n"
    )
    fake_tmux = tmp_path / "tmux"
    fake_tmux.write_text("#!/bin/sh\n")
    fake_tmux.chmod(0o755)
    from mphost.settings import HostSettings, TmuxAnchorSettings

    settings = HostSettings(tmux=TmuxAnchorSettings(tmux_bin=str(fake_tmux), retired_rc_markers=["MacOSConfigs tmux"]))
    res = host_phase.run_tmux_phase(object(), dry_run=False, settings=settings, home=tmp_path)
    assert res.ok is True and res.changed is True
    assert rc.read_text() == "# user line\n"


def test_python_phase_skips_when_minimal_and_reinstalls_direct_url_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Minimal profile with no python-*.txt and no plugins skips cleanly.
    pkg_dir = tmp_path / "packages"
    pkg_dir.mkdir()
    minimal = make_profile(tmp_path, packages_dir=pkg_dir)
    skipped = py_toolchain.run_phase(minimal, dry_run=True, runner=FakeRunner(strict=True))
    assert skipped.status == "skipped"

    # Plugin with direct file:// URL triggers --refresh-package and --reinstall-package.
    plugin_dir = tmp_path / "myplug"
    plugin_dir.mkdir()
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        "schema_version: 1\nname: myplug\nrequires:\n  python: ['myplug>=0.1.0']\n"
    )
    target = home / ".local" / "share" / "uv" / "python" / "cpython-3.15.2-macos-aarch64-none" / "bin" / "python3.15"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n")
    target.chmod(0o755)
    monkeypatch.setattr("mpcli.toolchains.find_tool", lambda ctx, name, *extra: "/fake/uv" if name == "uv" else None)
    fake = (
        FakeRunner()
        .on("/fake/uv", "python", "list", reply="cpython-3.15.2-macos-aarch64-none <download available>\n")
        .on("/fake/uv", "python", "find", reply=f"{target}\n")
        .on("/fake/uv")
    )
    prof_path = tmp_path / "p.yaml"
    prof_path.write_text(
        f'state_dir: "{tmp_path / "state"}"\ncache_dir: "{tmp_path / "cache"}"\n'
        f'machine: {{packages_dir: "{pkg_dir}"}}\n'
        f'plugins:\n  - source: "path:{plugin_dir}"\n'
    )
    outcome = py_toolchain.run_phase(load_profile(prof_path), dry_run=False, runner=fake)
    assert outcome.status == "changed", outcome.message
    compile_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "compile"])
    sync_argv = next(argv for argv in fake.argvs() if argv[1:3] == ["pip", "sync"])
    assert "--refresh-package" in compile_argv and "myplug" in compile_argv
    assert "--reinstall-package" in sync_argv and "myplug" in sync_argv
