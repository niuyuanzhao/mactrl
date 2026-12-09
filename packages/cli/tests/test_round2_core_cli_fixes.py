"""Round 2 behavioral regression tests covering mpcli P0/P1 defects.

Covers:
  - P0-01: resolve_source_dir() discovers <cache>/plugins/<owner>__mactrl and expand_env() never emits MACTRL_PLUGIN_DIR_*.
  - P0-09 (D-04): removing a plugin whose services appear in service_retired_labels never bricks load_profile() or plugin list.
  - P0-12 (S-44 & S-55): tmux_job/tmux_migration injects MACTRL_* env; _system_runbook validates all /usr/local/libexec/* args and emits unload-wait after retiring legacy system daemons.
  - P1-8 (S-53): mactrl apply enforces require_paths deferral and creates missing WatchPaths directories.
  - P1-10 (S-15): migrate_legacy_state defaults legacy_repo to <home>/Documents/MacOSConfigs when present.
  - P1-18 (D-07): brew upgrade --formula sets HOMEBREW_NO_INSTALL_CLEANUP=1.
  - P1-20 (D-19): disabling a plugin preserves pending npm/python ownership in ownership.json so the next sync prunes both npm and python packages.
  - P1-24 (Q2): --config DIR and MACTRL_CONFIG_DIR resolve profiles across mactrl commands.
"""

from __future__ import annotations

import json
from pathlib import Path
import warnings

import pytest
from typer.testing import CliRunner
import yaml

from mpcore.launchd import ServiceSpec
from mpcore.process import ProcessResult
from mpcli import brew, host as cli_host, main as cli_main, migrate
from mpcli.main import app
from mpcli.manifest import PlatformProfile, load_profile
from mpcli.plugins import (
    expand_env,
    load_ownership_ledger,
    record_plugin_ownership,
    resolve_profile_plugins,
    resolve_source_dir,
    run_plugin_uninstall,
)
from mpcli.toolchains import node as node_tc, python as py_tc


def _proc(argv, *, rc: int = 0, stdout: bytes | str = b"", stderr: bytes | str = b"") -> ProcessResult:
    out = stdout.encode("utf-8") if isinstance(stdout, str) else stdout
    err = stderr.encode("utf-8") if isinstance(stderr, str) else stderr
    return ProcessResult(argv=tuple(argv), returncode=rc, stdout=out, stderr=err, timed_out=False, duration_ms=1.0)


def test_p0_01_resolve_source_dir_finds_plugin_cache_and_no_legacy_plugin_dir_env(tmp_path: Path, monkeypatch) -> None:
    """P0-01: resolve_source_dir finds <cache>/plugins/<owner>__mactrl and expand_env omits MACTRL_PLUGIN_DIR_*."""
    monkeypatch.delenv("MACTRL_SOURCE_DIR", raising=False)
    cache_dir = tmp_path / "cache"
    cached_mono = cache_dir / "plugins" / "example__mactrl"
    (cached_mono / "packages" / "core").mkdir(parents=True)
    (cached_mono / "packages" / "core" / "pyproject.toml").write_text("[project]\nname='mactrl-core'\n", encoding="utf-8")

    profile = PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(cache_dir))
    assert resolve_source_dir(profile, env={}) == cached_mono.resolve()

    env = expand_env(
        {},
        profile,
        plugin_dirs={"uniclaudeproxy": str(cached_mono / "packages" / "gateway")},
    )
    assert env["MACTRL_SOURCE_DIR"] == str(cached_mono.resolve())
    assert not any(k.startswith("MACTRL_PLUGIN_DIR_") for k in env)


def test_p0_09_plugin_remove_with_orphaned_retired_labels_does_not_brick_profile(tmp_path: Path, monkeypatch) -> None:
    """P0-09 (D-04): removing a plugin whose services are listed in service_retired_labels does not brick load_profile()."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    plugin_dir = tmp_path / "plug-gw"
    plugin_dir.mkdir()
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": "demo-gw",
            "services": [
                {
                    "label": "org.example.gw-agent",
                    "domain": "gui",
                    "program_arguments": ["/usr/bin/true"],
                    "plist_dir": "{home}/Library/LaunchAgents",
                }
            ],
        }),
        encoding="utf-8",
    )

    profile_path = tmp_path / "workstation.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["core"],
            "plugins": [{"name": "demo-gw", "source": f"path:{plugin_dir}", "module": "core"}],
            "services": [
                {
                    "label": "org.example.keep",
                    "domain": "gui",
                    "program_arguments": ["/usr/bin/true"],
                    "plist_dir": "{home}/Library/LaunchAgents",
                }
            ],
            "service_retired_labels": {
                "org.example.gw-agent": ["com.legacy.gw-agent"],
                "org.example.keep": ["com.legacy.keep"],
            },
        }),
        encoding="utf-8",
    )

    runner = CliRunner()
    res_rm = runner.invoke(app, ["plugin", "remove", "demo-gw", "--profile", str(profile_path)])
    assert res_rm.exit_code == 0, res_rm.output

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        reloaded = load_profile(profile_path, export_env=False)
    assert [s.label for s in reloaded.services] == ["org.example.keep"]
    assert any("org.example.gw-agent" in str(w.message) for w in caught)

    res_list = runner.invoke(app, ["plugin", "list", "--profile", str(profile_path), "--json"])
    assert res_list.exit_code == 0, res_list.output
    assert json.loads(res_list.output)["plugins"] == []


def test_p0_12_s44_tmux_job_and_migration_inject_mactrl_env(tmp_path: Path, monkeypatch) -> None:
    """P0-12 (S-44): tmux_job() and tmux_migration() inject canonical MACTRL_* env into tmux-job.json and migration job."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    (host_dir / "host.yaml").write_text(
        yaml.safe_dump({
            "anchor": {
                "app_path": str(home / "Applications" / "Workspace Host.app"),
                "executable_name": "workspace-host",
                "payload": "/usr/bin/true",
            },
            "tmux": {
                "label": "org.example.tmux",
                "socket": "test-sock",
                "plist_dir": str(home / "Library" / "LaunchAgents"),
            },
        }),
        encoding="utf-8",
    )
    profile_path = tmp_path / "profiles" / "ws.yaml"
    profile_path.parent.mkdir()
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "machine": {"host_dir": str(host_dir)},
            "services": [
                {
                    "label": "org.example.tmux",
                    "domain": "gui",
                    "program_arguments": ["/usr/bin/true"],
                    "environment_variables": {"LANG": "en_US.UTF-8"},
                    "plist_dir": str(home / "Library" / "LaunchAgents"),
                }
            ],
        }),
        encoding="utf-8",
    )
    loaded = load_profile(profile_path, export_env=False)
    job = cli_host.tmux_job(loaded)
    assert job.environment_variables["MACTRL_STATE_DIR"] == str(tmp_path / "state")
    assert job.environment_variables["MACTRL_CACHE_DIR"] == str(tmp_path / "cache")
    assert job.environment_variables["MACTRL_CONFIG_DIR"] == str(profile_path.parent.resolve())
    assert job.environment_variables["LANG"] == "en_US.UTF-8"

    captured_spec: dict[str, ServiceSpec] = {}
    monkeypatch.setattr(
        cli_host,
        "run_migration_job",
        lambda spec, *, adapter, log_path: captured_spec.setdefault("spec", spec) is not None,
    )
    res = cli_host.tmux_migration(loaded, dry_run=False)
    assert res.status == "changed"
    written_job = json.loads((tmp_path / "state" / "machine" / "host" / "tmux-job.json").read_text(encoding="utf-8"))
    assert written_job["environment_variables"]["MACTRL_STATE_DIR"] == str(tmp_path / "state")
    assert captured_spec["spec"].environment_variables["MACTRL_STATE_DIR"] == str(tmp_path / "state")


def test_p0_12_s55_system_runbook_checks_all_staged_args_and_emits_unload_wait(tmp_path: Path, monkeypatch) -> None:
    """P0-12 (S-55): _system_runbook checks argv[2] staged files and emits unload-wait step after retiring legacy daemons."""
    from mpcore.reconcile import PlanAction, ReconcilePlan, ResourceItem

    daemon_dir = tmp_path / "LaunchDaemons"
    daemon_dir.mkdir()
    (daemon_dir / "com.legacy.net.plist").write_text("<plist/>\n", encoding="utf-8")

    # Missing argv[2] (companion staged config under /usr/local/libexec/) must block retirement & bootstrap.
    staged_script = "/usr/local/libexec/test-daemon/daemon.py"
    staged_conf = "/usr/local/libexec/test-daemon/profiles.conf"
    real_is_file = Path.is_file

    def fake_is_file_missing_conf(self: Path) -> bool:
        if str(self) == staged_script:
            return True
        if str(self) == staged_conf:
            return False
        return real_is_file(self)

    spec = ServiceSpec(
        label="org.example.net",
        domain="system",
        program_arguments=["/usr/bin/python3", staged_script, staged_conf],
        plist_dir=str(daemon_dir),
    )
    profile = PlatformProfile(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        host={"staging_dir": str(tmp_path / "staging")},
        services=[spec],
        service_retired_labels={"org.example.net": ["com.legacy.net"]},
    )
    adapter = type("A", (), {"_plist_dir": daemon_dir, "domain": "system"})()
    desired = [ResourceItem(id="org.example.net", desired_state=spec)]
    plan = ReconcilePlan(
        adapter_name="launchd",
        actions=[PlanAction(op="add", id="org.example.net", reason="missing", payload=spec)],
    )

    monkeypatch.setattr(Path, "is_file", fake_is_file_missing_conf)
    blocked = cli_main._system_runbook(profile, plan, desired, adapter=adapter)
    assert not blocked["verified"]
    assert blocked["privileged_runbook"] == ""
    assert any(staged_conf in err for err in blocked["errors"])

    # Once BOTH staged files exist, retirement emits bootout + rm + repeat_until_failure print wait before bootstrap.
    def fake_is_file_all_present(self: Path) -> bool:
        if str(self) in (staged_script, staged_conf):
            return True
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", fake_is_file_all_present)
    ready = cli_main._system_runbook(profile, plan, desired, adapter=adapter)
    rb = ready["privileged_runbook"]
    assert "bootout system/com.legacy.net" in rb
    assert "while /usr/bin/sudo /bin/launchctl print system/com.legacy.net" in rb
    assert rb.index("print system/com.legacy.net") < rb.index("bootstrap system")


def test_p1_08_apply_enforces_require_paths_and_creates_watch_path_dirs(tmp_path: Path, monkeypatch) -> None:
    """P1-8 (S-53): mactrl apply defers GUI services whose require_paths are missing and creates WatchPaths dirs when ready."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    plugin_dir = tmp_path / "plug-watch"
    plugin_dir.mkdir()
    req_dir = tmp_path / "prereq-dir"
    watch_dir = tmp_path / "state" / "watched" / "sub"
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": "plug-watch",
            "services": [
                {
                    "label": "org.example.watcher",
                    "domain": "gui",
                    "program_arguments": ["/usr/bin/true"],
                    "watch_paths": [str(watch_dir)],
                    "require_paths": [str(req_dir)],
                    "plist_dir": str(home / "Library" / "LaunchAgents"),
                }
            ],
        }),
        encoding="utf-8",
    )
    profile_path = tmp_path / "ws.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["core"],
            "plugins": [{"name": "plug-watch", "source": f"path:{plugin_dir}", "module": "core"}],
        }),
        encoding="utf-8",
    )

    loaded_labels: set[str] = set()

    def fake_launchctl(argv):
        cmd = list(argv)
        if cmd[1] == "print":
            lbl = cmd[2].split("/", 2)[-1]
            if lbl in loaded_labels:
                return _proc(cmd, stdout="state = running\npid = 123\n")
            return _proc(cmd, rc=3, stderr="Could not find service")
        if cmd[1] == "bootstrap":
            lbl = Path(cmd[3]).stem
            loaded_labels.add(lbl)
            return _proc(cmd)
        return _proc(cmd)

    # Without prerequisite path, apply defers and does NOT create watch_dir or bootstrap.
    first = cli_main.run_apply(profile_path, dry_run=False, runner=fake_launchctl)
    assert not first["ok"]
    assert not watch_dir.exists()
    assert "org.example.watcher" not in loaded_labels
    assert any("org.example.watcher" in err for rep in first["reports"] for err in rep["errors"])

    # Once prerequisite exists, apply creates WatchPaths directory and bootstraps cleanly.
    req_dir.mkdir()
    second = cli_main.run_apply(profile_path, dry_run=False, runner=fake_launchctl)
    assert second["ok"], second
    assert watch_dir.is_dir()
    assert "org.example.watcher" in loaded_labels


def test_p1_10_migrate_legacy_state_defaults_legacy_repo_when_present(tmp_path: Path, monkeypatch) -> None:
    """P1-10 (S-15): migrate_legacy_state falls back to <home>/Documents/MacOSConfigs when --legacy-repo is omitted."""
    home = tmp_path / "home"
    default_repo = home / "Documents" / "MacOSConfigs"
    (default_repo / "workspace").mkdir(parents=True)
    (default_repo / "workspace" / "hosts.yaml").write_text("hosts:\n- alias: local\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    profile = PlatformProfile(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"))
    res = migrate.migrate_legacy_state(profile, dry_run=False)
    assert res.status == "changed"
    copied = tmp_path / "state" / "workspace" / "hosts.yaml"
    assert copied.is_file() and "alias: local" in copied.read_text(encoding="utf-8")


def test_p1_18_brew_upgrade_sets_no_install_cleanup_env(tmp_path: Path, monkeypatch) -> None:
    """P1-18 (D-07): brew upgrade --formula passes HOMEBREW_NO_INSTALL_CLEANUP=1."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(brew, "find_brew", lambda: "/fake/brew")
    monkeypatch.setattr(brew, "detect_running_cellar_formulae", lambda paths=None: ("mactrl", "python@3.13"))
    monkeypatch.setattr(brew, "detect_self_homebrew_pin", lambda executable=None: ("example/tap", "example/tap/mactrl"))

    pkgs = tmp_path / "packages"
    pkgs.mkdir()
    (pkgs / "homebrew.toml").write_text('formulae = ["jq"]\n', encoding="utf-8")
    profile = PlatformProfile(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        machine={"packages_dir": str(pkgs)},
    )
    seen_envs: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_runner(argv, *, env=None, **_kw):
        seen_envs.append((list(argv), env))
        if list(argv) == ["/fake/brew", "outdated", "--formula", "--quiet"]:
            return _proc(argv, stdout="mactrl\njq\n")
        return _proc(argv)

    res = brew.run_upgrade_phase(profile, dry_run=False, runner=fake_runner)
    assert res.status == "changed"
    formula_upgrade = [env for argv, env in seen_envs if argv[:3] == ["/fake/brew", "upgrade", "--formula"]]
    assert len(formula_upgrade) == 1
    assert formula_upgrade[0] is not None and formula_upgrade[0].get("HOMEBREW_NO_INSTALL_CLEANUP") == "1"


def test_p1_20_disable_plugin_retains_ownership_until_next_sync_prunes_npm_and_python(tmp_path: Path, monkeypatch) -> None:
    """P1-20 (D-19): disabling the last plugin keeps pending_prune ownership so next sync prunes npm + python."""
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{local_bin}:/usr/bin:/bin")

    plugin_dir = tmp_path / "solo-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": "solo-plugin",
            "requires": {"npm": ["demo-cli"], "python": ["demo-py>=1.0"]},
        }),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    cache_dir = tmp_path / "cache"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(cache_dir),
            "enabled_modules": ["core"],
            "plugins": [{"name": "solo-plugin", "source": f"path:{plugin_dir}", "module": "core"}],
        }),
        encoding="utf-8",
    )

    loaded_before = load_profile(profile_path, export_env=False)
    record_plugin_ownership(loaded_before, resolve_profile_plugins(loaded_before))

    # Disable plugin via CLI (runs run_plugin_uninstall).
    res_disable = CliRunner().invoke(app, ["plugin", "disable", "solo-plugin", "--profile", str(profile_path)])
    assert res_disable.exit_code == 0, res_disable.output

    # Ownership entry MUST remain marked pending_prune so the next sync can prune npm + python.
    ledger = load_ownership_ledger(state_dir)
    assert ledger["plugins"]["solo-plugin"]["pending_prune"] is True
    assert ledger["plugins"]["solo-plugin"]["npm"] == ["demo-cli"]
    assert any(req.startswith("demo-py") for req in ledger["plugins"]["solo-plugin"]["python"])

    # Simulate next sync: node phase prunes demo-cli even though 0 npm globals are now declared.
    loaded_after = load_profile(profile_path, export_env=False)
    npm_mod = home / ".local" / "share" / "node" / "npm-global" / "lib" / "node_modules" / "demo-cli"
    npm_mod.mkdir(parents=True)
    (npm_mod / "package.json").write_text('{"name":"demo-cli"}', encoding="utf-8")
    monkeypatch.setattr(node_tc, "ensure_formula", lambda *_a, **_kw: "/fake/fnm")
    node_bin = home / ".local" / "share" / "node" / "node-versions" / "v22.0.0" / "installation" / "bin"
    node_bin.mkdir(parents=True)
    for b in ("node", "npm", "npx"):
        p = node_bin / b
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    npm_calls: list[list[str]] = []

    def fake_node_runner(argv, **_kw):
        npm_calls.append(list(argv))
        if argv[:2] == ["/fake/fnm", "list"]:
            return _proc(argv, stdout="* v22.0.0 lts-latest\n")
        return _proc(argv)

    node_res = node_tc.run_phase(loaded_after, dry_run=False, runner=fake_node_runner)
    assert node_res.status == "changed", node_res.message
    assert any("uninstall" in c and "demo-cli" in c for c in npm_calls)
    assert load_ownership_ledger(state_dir)["plugins"]["solo-plugin"]["npm"] == []

    # Next sync: python phase does NOT skip when pending_prune is set; it compiles/syncs empty lock and clears ledger.
    fake_py = home / ".local" / "share" / "uv" / "python" / "cpython-3.13.5-macos-aarch64-none" / "bin" / "python3.13"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("#!/bin/sh\nexit 0\n")
    fake_py.chmod(0o755)
    monkeypatch.setattr(py_tc, "ensure_formula", lambda *_a, **_kw: "/fake/uv")
    py_calls: list[list[str]] = []

    def fake_py_runner(argv, **_kw):
        py_calls.append(list(argv))
        if argv[:3] == ["/fake/uv", "python", "list"]:
            return _proc(argv, stdout="cpython-3.13.5-macos-aarch64-none\n")
        if argv[:3] == ["/fake/uv", "python", "find"]:
            return _proc(argv, stdout=f"{fake_py}\n")
        return _proc(argv)

    py_res = py_tc.run_phase(loaded_after, dry_run=False, runner=fake_py_runner)
    assert py_res.status == "changed"
    assert any(c[:3] == ["/fake/uv", "pip", "sync"] for c in py_calls)
    assert "solo-plugin" not in load_ownership_ledger(state_dir)["plugins"]


def test_p1_24_config_flag_and_mactrl_config_dir_resolve_profile(tmp_path: Path, monkeypatch) -> None:
    """P1-24 (Q2): --config DIR and MACTRL_CONFIG_DIR resolve profiles/workstation.yaml without --profile."""
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)

    cfg_dir = tmp_path / "my-config"
    (cfg_dir / "profiles").mkdir(parents=True)
    (cfg_dir / "profiles" / "workstation.yaml").write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
        }),
        encoding="utf-8",
    )

    runner = CliRunner()
    res_flag = runner.invoke(app, ["doctor", "--config", str(cfg_dir), "--json"])
    assert res_flag.exit_code == 0, res_flag.output
    assert json.loads(res_flag.output)["ok"] is True

    monkeypatch.setenv("MACTRL_CONFIG_DIR", str(cfg_dir))
    res_env = runner.invoke(app, ["doctor", "--json"])
    assert res_env.exit_code == 0, res_env.output
    assert json.loads(res_env.output)["ok"] is True

    # `mactrl init --config <new_dir>` scaffolds cleanly.
    init_dir = tmp_path / "fresh-config"
    res_init = runner.invoke(app, ["init", "--config", str(init_dir), "--json"])
    assert res_init.exit_code == 0, res_init.output
    assert (init_dir / "profile.yaml").is_file()


def test_p1_24_round3_subcommands_precedence_and_profiles_dir_layout(tmp_path: Path, monkeypatch) -> None:
    """P1-24 (Q2 Round 3): all subcommands accept --config/$MACTRL_CONFIG_DIR, explicit --config beats $MACTRL_PROFILE, and direct workstation.yaml/single-YAML dirs resolve."""
    from mpcli.cli_support import resolve_profile_from_config_dir

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)

    # Bug C: MACTRL_CONFIG_DIR pointing directly to a profiles/ directory (`workstation.yaml` or single YAML).
    shell_dir = tmp_path / "shell"
    shell_dir.mkdir()
    (shell_dir / "shell.toml").write_text("fastfetch = false\nterminal_autoquit = true\nplugins = []\n", encoding="utf-8")
    profiles_only = tmp_path / "direct-profiles"
    profiles_only.mkdir()
    direct_ws = profiles_only / "workstation.yaml"
    direct_ws.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "st-direct"),
            "cache_dir": str(tmp_path / "ca-direct"),
            "machine": {"shell_dir": str(shell_dir)},
        }),
        encoding="utf-8",
    )
    assert resolve_profile_from_config_dir(profiles_only) == direct_ws

    single_yaml_dir = tmp_path / "single-yaml-dir"
    single_yaml_dir.mkdir()
    single_yaml = single_yaml_dir / "laptop.yaml"
    single_yaml.write_text(
        yaml.safe_dump({"state_dir": str(tmp_path / "st-single"), "cache_dir": str(tmp_path / "ca-single")}),
        encoding="utf-8",
    )
    assert resolve_profile_from_config_dir(single_yaml_dir) == single_yaml

    # Bug A: subcommands formerly bound to required ProfilePath MUST accept MACTRL_CONFIG_DIR & --config without rc=2.
    runner = CliRunner()
    monkeypatch.setenv("MACTRL_CONFIG_DIR", str(profiles_only))
    for argv in (
        ["zsh", "--dry-run", "--json"],
        ["sync-python", "--dry-run", "--json"],
        ["fonts", "--dry-run", "--json"],
        ["hammerspoon", "--dry-run", "--json"],
        ["restart-stale", "--dry-run", "--json"],
        ["migrate-legacy-state", "--dry-run", "--json"],
    ):
        res = runner.invoke(app, argv)
        assert "Missing option '--profile'" not in res.output, f"{argv}: {res.output}"
        assert res.exit_code == 0, f"{argv} exited {res.exit_code}: {res.output}"

    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)
    res_zsh_cfg = runner.invoke(app, ["zsh", "--config", str(profiles_only), "--dry-run", "--json"])
    assert res_zsh_cfg.exit_code == 0, res_zsh_cfg.output

    # Bug B: explicit --config <other> MUST override env MACTRL_PROFILE across doctor, phases, sync, update, zsh.
    env_dir = tmp_path / "env-cfg"
    env_dir.mkdir()
    env_profile = env_dir / "workstation.yaml"
    env_profile.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "st-env"),
            "cache_dir": str(tmp_path / "ca-env"),
            "machine": {"shell_dir": str(shell_dir)},
        }),
        encoding="utf-8",
    )
    other_dir = tmp_path / "other-cfg"
    other_dir.mkdir()
    other_profile = other_dir / "workstation.yaml"
    other_profile.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "st-other"),
            "cache_dir": str(tmp_path / "ca-other"),
            "machine": {"shell_dir": str(shell_dir)},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MACTRL_PROFILE", str(env_profile))

    captured_doctor: list[Path] = []
    orig_doctor = cli_main._HANDLERS["doctor"]

    def spy_doctor(target, **kwargs):
        captured_doctor.append(target)
        return orig_doctor(target, **kwargs)

    monkeypatch.setitem(cli_main._HANDLERS, "doctor", spy_doctor)

    res_doc = runner.invoke(app, ["doctor", "--config", str(other_dir), "--json"])
    assert res_doc.exit_code == 0, res_doc.output
    assert captured_doctor == [other_profile]

    # Explicit --profile still beats explicit --config.
    captured_doctor.clear()
    res_both = runner.invoke(app, ["doctor", "--profile", str(env_profile), "--config", str(other_dir), "--json"])
    assert res_both.exit_code == 0, res_both.output
    assert captured_doctor == [env_profile]

    # Env $MACTRL_PROFILE beats env $MACTRL_CONFIG_DIR when neither CLI flag is passed.
    captured_doctor.clear()
    monkeypatch.setenv("MACTRL_CONFIG_DIR", str(other_dir))
    res_env_prec = runner.invoke(app, ["doctor", "--json"])
    assert res_env_prec.exit_code == 0, res_env_prec.output
    assert captured_doctor == [env_profile]
    monkeypatch.delenv("MACTRL_CONFIG_DIR", raising=False)

    # `mactrl update --config <other> --only zsh --dry-run --json` honors --config over $MACTRL_PROFILE.
    captured_sync: list[Path] = []
    import mpcli.commands as cli_commands

    orig_sync_cmd = cli_commands.sync_command

    def spy_sync(ctx, profile, **kwargs):
        captured_sync.append(profile)
        return orig_sync_cmd(ctx, profile, **kwargs)

    monkeypatch.setattr(cli_commands, "sync_command", spy_sync)
    res_upd = runner.invoke(app, ["update", "--config", str(other_dir), "--only", "zsh", "--dry-run", "--json"])
    assert res_upd.exit_code == 0, res_upd.output
    assert captured_sync == [other_profile]


def test_d19_hand_edited_yaml_plugin_removal_prunes_and_clears_ownership(tmp_path: Path, monkeypatch) -> None:
    """D-19 Round 3: removing a plugin by hand-editing YAML (without `mactrl plugin remove`) still marks pending_prune and prunes npm/python on next sync."""
    from mpcli.toolchains import python as py_tc

    plugin_dir = tmp_path / "plug-hand"
    plugin_dir.mkdir()
    (plugin_dir / "mactrl-plugin.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": "hand-plugin",
            "requires": {"npm": ["hand-cli"], "python": ["hand-py>=0.1"]},
        }),
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    cache_dir = tmp_path / "cache"
    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(cache_dir),
            "enabled_modules": ["core"],
            "plugins": [{"name": "hand-plugin", "source": f"path:{plugin_dir}", "module": "core"}],
        }),
        encoding="utf-8",
    )

    loaded_before = load_profile(profile_path, export_env=False)
    record_plugin_ownership(loaded_before, resolve_profile_plugins(loaded_before))

    # User hand-edits profile.yaml to remove hand-plugin without running `mactrl plugin remove`.
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(cache_dir),
            "enabled_modules": ["core"],
            "plugins": [],
        }),
        encoding="utf-8",
    )
    loaded_after = load_profile(profile_path, export_env=False)

    # Even BEFORE record_plugin_ownership runs, _has_pending_python_prune sees the inactive ledger entry.
    assert py_tc._has_pending_python_prune(loaded_after) is True

    # record_plugin_ownership marks inactive entries with remaining npm/python as pending_prune=True.
    updated = record_plugin_ownership(loaded_after, resolve_profile_plugins(loaded_after))
    assert updated["plugins"]["hand-plugin"]["pending_prune"] is True
    assert updated["plugins"]["hand-plugin"]["npm"] == ["hand-cli"]

    # After node and python syncs clear their respective managers, the entry is removed from ownership.json.
    from mpcli.plugins import clear_pending_pruned_ownership

    clear_pending_pruned_ownership(state_dir, "npm", active_plugins=[])
    mid = load_ownership_ledger(state_dir)
    assert mid["plugins"]["hand-plugin"]["npm"] == []
    assert any(req.startswith("hand-py") for req in mid["plugins"]["hand-plugin"]["python"])

    clear_pending_pruned_ownership(state_dir, "python", active_plugins=[])
    assert "hand-plugin" not in load_ownership_ledger(state_dir)["plugins"]
