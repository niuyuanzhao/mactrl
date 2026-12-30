"""Standalone `mactrl-docker` CLI tests: `--wrapper-manifest`, `--config`, sync, upgrade, inventory, completions."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from mpcontainers.cli import load_config_view, main
from mpcontainers.commands import COMMANDS
from mpcontainers.lifecycle import Ports
from mpcontainers.manifest import wrapper_manifest
from mpcontainers.settings import resolve_profile
from test_lifecycle import GATEWAY, NOW, FakeDocker, fixed_fingerprint, is_compose, responder


def _write_stacks_yaml(tmp_path: Path, stacks: dict | None = None, **extra) -> Path:
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir(exist_ok=True)
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    cfg = tmp_path / "stacks.json"
    cfg.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "compose_dir": str(compose_dir),
        "orbstack_app": str(tmp_path / "OrbStack.app"),
        "stacks": GATEWAY if stacks is None else stacks,
        **extra,
    }))
    return cfg


def _run_cli(tmp_path: Path, argv: list[str], fake: FakeDocker | None = None, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    ports = None if fake is None else Ports(
        run=fake, environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda s: None,
        host=lambda: "host-a", http_status=lambda url, timeout: 200,
    )
    code = main(argv, ports=ports, home=tmp_path / "home", out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("placeholder", ["{docker_config}", "/fixtures/{home}/stacks.yaml"])
def test_wrapper_manifest_schema_v1_contract(tmp_path, placeholder):
    argv = ["mactrl-docker", "--config", placeholder]
    command = {
        "argv": argv,
        "when_installed": "mactrl-docker",
        "completion_argv": [*argv, "completions"],
        "description": "Container runtime and Compose stack management (completions: subcommands, stacks).",
    }
    expected = {
        "schema_version": 1,
        "name": "mactrl-docker",
        "package": "mpcontainers",
        "description": "Opt-in container stack reconciliation, build-input fingerprinting, and OrbStack lifecycle CLI.",
        "cli": {"binary": "mactrl-docker", "module": "mpcontainers.cli", "commands": [{"name": "docker", **command}]},
        "phases": [{
            "name": "docker", "kind": "step", "title": "Container runtime and stacks",
            "argv": [*argv, "upgrade"], "when_installed": "mactrl-docker",
            "after": ["sourceforge-apps", "okular-launcher", "model-context"], "before": ["pake", "services"],
            "dry_run_args": ["--dry-run"], "json_args": ["--json"], "optional": True,
        }],
        "commands": {"docker": {**command, "subcommand_completion_argv": {
            sub: [*argv, "completions", "stacks"]
            for sub in ("build", "pull", "up", "down", "logs", "unlock", "sync", "upgrade")
        }}},
        "inventory": [{"name": "docker", "argv": [*argv, "inventory", "--json"], "when_installed": "mactrl-docker"}],
        "requires": {"brew_casks": ["orbstack"], "python": ["mactrl-docker>=0.1.0"]},
        "claude_fragment": None,
    }
    assert wrapper_manifest(placeholder) == expected
    if placeholder == "{docker_config}":
        code, out, err = _run_cli(tmp_path, ["--wrapper-manifest"])
        assert code == 0 and not err
        assert json.loads(out) == expected


def test_load_config_view_accepts_standalone_and_profile_formats(tmp_path, monkeypatch):
    standalone = _write_stacks_yaml(tmp_path)
    view = load_config_view(standalone)
    assert "containers" in view.enabled_modules
    assert view.containers is not None and view.containers.stacks["gateway"].enabled is True
    assert view.config_dir == str(tmp_path.resolve())

    profile_style = tmp_path / "profile.json"
    profile_style.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "enabled_modules": ["containers"],
        "containers": {"project_prefix": "mp-", "stacks": {}},
    }))
    from mpcontainers.cli import SnapshotLoader

    loads = []
    load = SnapshotLoader.load

    def record_load(loader):
        loads.append(loader)
        return load(loader)

    monkeypatch.setattr(SnapshotLoader, "load", record_load)
    pview = load_config_view(profile_style, environ={})
    assert len(loads) == 1
    assert pview.containers is not None and pview.containers.project_prefix == "mp-"
    assert pview.config_dir == str(tmp_path.resolve())


@pytest.mark.parametrize("key, value", [
    ("data_root", "~/old-data"),
    ("moves", [{"from": "old", "to": "new"}]),
])
@pytest.mark.parametrize("nested", [False, True], ids=["standalone", "profile"])
def test_cli_rejects_retired_legacy_migration_fields(tmp_path, key, value, nested):
    cfg = _write_stacks_yaml(tmp_path, legacy={key: value})
    if nested:
        doc = json.loads(cfg.read_text())
        settings = {name: doc.pop(name) for name in ("state_dir", "cache_dir")}
        cfg.write_text(json.dumps({**settings, "enabled_modules": ["containers"], "containers": doc}))
    fake = FakeDocker(lambda argv: pytest.fail(f"Unexpected command: {argv}"))
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "sync"], fake)
    assert code == 2 and not out
    field = f"containers.legacy.{key}:" if nested else f"legacy.{key}\n"
    assert field in err and "extra_forbidden" in err
    assert fake.calls == [] and not (tmp_path / "state").exists()


def test_standalone_cli_sync_vs_upgrade_inventory_completions_and_subcommands(tmp_path, monkeypatch):
    cfg = _write_stacks_yaml(tmp_path, {"aistudio2api": {"enabled": True}})
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))

    # sync --dry-run --json ONLY runs sync (dirs/config/projections), NEVER daemon/pull/build/up!
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "sync", "--dry-run", "--json"], fake)
    assert code == 0 and not err
    payload = json.loads(out)
    assert payload["name"] == "docker" and payload["ok"] is True and payload["status"] == "ok"
    step_names = {step["name"] for step in payload["steps"]}
    assert "data-dirs" in step_names
    assert "docker-daemon" not in step_names
    assert not any(name.startswith(("pull:", "build:", "replace:", "cleanup:")) for name in step_names)
    assert not fake.matching(lambda argv: is_compose(argv, "pull") or is_compose(argv, "up") or is_compose(argv, "build"))

    # plain sync (without --json/--dry-run) ALSO only runs sync, never starting/pulling containers.
    fake_plain = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "sync"], fake_plain)
    assert code == 0 and not err
    assert "data-dirs" in out and "docker-daemon" not in out
    assert not fake_plain.matching(lambda argv: is_compose(argv, "pull") or is_compose(argv, "up"))

    # upgrade --dry-run --json runs the full upgrade phase (sync + daemon + pull/build/replace/cleanup).
    fake_up = FakeDocker(responder(tmp_path / "state" / "containers", running=("aistudio2api",)))
    fixed_fingerprint(monkeypatch)
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "upgrade", "--dry-run", "--json"], fake_up)
    assert code == 0 and not err
    up_payload = json.loads(out)
    up_names = {step["name"] for step in up_payload["steps"]}
    assert {"data-dirs", "docker-daemon", "build:aistudio2api", "pull:aistudio2api", "replace:aistudio2api"} <= up_names

    # inventory --json returns selection/dependencies/pending_deletion/missing.
    monkeypatch.setattr("mpcontainers.phases.shutil.which", lambda name, path=None: None)
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "inventory", "--json"], fake)
    assert code == 0 and not err
    inv = json.loads(out)
    assert inv["selection"]["docker/stack"] == ["aistudio2api"]
    assert inv["missing"]["docker/runtime"] == ["docker-cli"]

    # completions subcommands & stacks.
    code, out, _ = _run_cli(tmp_path, ["completions"])
    assert code == 0 and {"up", "down", "upgrade", "sync", "logs", "list", "inventory", "browser-login"} <= set(out.split())
    code, out, _ = _run_cli(tmp_path, ["--config", str(cfg), "completions", "stacks"])
    assert code == 0 and "aistudio2api" in out.split() and "gateway" in out.split()

    # list / doctor / locks / unlock work directly via --config.
    code, out, _ = _run_cli(tmp_path, ["--config", str(cfg), "list"], fake)
    assert code == 0 and "Data root:" in out and "aistudio2api" in out
    code, out, _ = _run_cli(tmp_path, ["--config", str(cfg), "doctor"], fake)
    assert code == 0 and "data_root:" in out
    code, out, _ = _run_cli(tmp_path, ["--config", str(cfg), "locks"], fake)
    assert code == 0 and "No reservations." in out
    code, out, _ = _run_cli(tmp_path, ["--config", str(cfg), "unlock", "aistudio2api"], fake)
    assert code == 0 and "[ok] unlock:aistudio2api" in out


def test_standalone_cli_requires_config_supports_env_fallback_and_rejects_unknown_commands(tmp_path, monkeypatch):
    monkeypatch.delenv("MACTRL_DOCKER_CONFIG", raising=False)
    monkeypatch.delenv("DOCKTEND_CONFIG", raising=False)
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    code, _, err = _run_cli(tmp_path, ["list"])
    assert code == 2 and "--config" in err and "MACTRL_DOCKER_CONFIG" in err

    cfg = _write_stacks_yaml(tmp_path)
    monkeypatch.setenv("MACTRL_PROFILE", str(cfg))
    code, out, err = _run_cli(tmp_path, ["list"])
    assert code == 0 and not err and "gateway" in out
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)

    monkeypatch.setenv("DOCKTEND_CONFIG", str(cfg))
    code, out, err = _run_cli(tmp_path, ["list"])
    assert code == 0 and not err and "gateway" in out

    monkeypatch.setenv("MACTRL_DOCKER_CONFIG", str(cfg))
    code, out, err = _run_cli(tmp_path, ["list"])
    assert code == 0 and not err and "gateway" in out

    code, _, err = _run_cli(tmp_path, ["--config", str(cfg), "unknown-cmd"])
    assert code == 2 and "Unknown mactrl-docker command" in err


def test_help_on_every_command_returns_zero_with_zero_side_effects(tmp_path, monkeypatch):
    """Every subcommand with -h/--help (with/without --config, or after positionals) exits 0 and runs nothing."""
    import mpcontainers.cli as cli_mod

    monkeypatch.delenv("MACTRL_DOCKER_CONFIG", raising=False)
    monkeypatch.delenv("DOCKTEND_CONFIG", raising=False)
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)

    cfg = _write_stacks_yaml(tmp_path)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))

    def _boom(*_args, **_kwargs):
        raise AssertionError("ContainerManager / loader must never execute on --help")

    monkeypatch.setattr(cli_mod, "ContainerManager", _boom)
    monkeypatch.setattr(cli_mod, "run_docker_phase", _boom)
    monkeypatch.setattr(cli_mod, "run_docker_sync", _boom)
    monkeypatch.setattr(cli_mod, "list_inventory", _boom)

    # Top-level help forms.
    for argv in (["--help"], ["-h"], ["--config", str(cfg), "--help"], ["--help", "legacy-shutdown"]):
        code, out, err = _run_cli(tmp_path, argv, fake)
        assert code == 0 and not err and "usage: mactrl-docker" in out, (argv, code, out, err)

    # Missing argument to --config returns 2 cleanly.
    code, _, err = _run_cli(tmp_path, ["--config"], fake)
    assert code == 2 and "--config requires" in err

    # Every subcommand with -h and --help, both without --config and with --config (even nonexistent path).
    all_cmds = (*COMMANDS, "inventory", "completions", "uninstall", "gemini-web", "browser-login")
    for cmd in all_cmds:
        for flag in ("--help", "-h"):
            for prefix in ([], ["--config", str(cfg)], ["--config", str(tmp_path / "does-not-exist.yaml")]):
                code, out, err = _run_cli(tmp_path, [*prefix, cmd, flag], fake)
                assert code == 0, (cmd, flag, prefix, err)
                assert err == "", (cmd, flag, prefix, err)
                assert f"usage: mactrl-docker {cmd}" in out, (cmd, flag, prefix, out)

    # Help after positional arguments or flags must still print subcommand help with zero side effects.
    positional_help_cases = [
        ["down", "bifrost", "--help"],
        ["--config", str(cfg), "down", "bifrost", "--help"],
        ["--config", str(cfg), "unlock", "gateway", "-h"],
        ["--config", str(cfg), "bootstrap", "gateway", "--fresh", "--help"],
        ["--config", str(cfg), "up-service", "search-rag", "searxng", "--help"],
        ["completions", "stacks", "--help"],
    ]
    for argv in positional_help_cases:
        code, out, err = _run_cli(tmp_path, argv, fake)
        assert code == 0 and not err and "usage: mactrl-docker " in out, (argv, code, out, err)
    code, out, err = _run_cli(tmp_path, ["browser-login", "capture", "--help"], fake)
    assert code == 0 and not err and "--out PATH" in out and "--timeout-s" in out
    assert fake.calls == []


def test_standalone_cli_bootstrap_fresh_and_mutual_exclusion(tmp_path):
    cfg = _write_stacks_yaml(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "bootstrap", "gateway", "--fresh"], fake)
    assert code == 0 and not err and "bootstrap:gateway" in out
    hooks = fake.matching(lambda a: a[0] == GATEWAY["gateway"]["deploy_hook"][0])
    assert len(hooks) == 1 and hooks[0][1] == "bootstrap" and "--fresh" in hooks[0] and "--incumbent" not in hooks[0]

    code, _, err = _run_cli(
        tmp_path, ["--config", str(cfg), "bootstrap", "gateway", "--fresh", "--incumbent", "old"], fake
    )
    assert code == 2 and err


def test_template_expansion_in_standalone_stacks_config(tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    custom_compose = cfg_dir / "custom-rag.yaml"
    custom_compose.write_text("services: {}\n")
    cfg = cfg_dir / "stacks.json"
    cfg.write_text(json.dumps({
        "state_dir": "{home}/state",
        "cache_dir": "{home}/cache",
        "data_root": "{state_dir}/docker-data",
        "compose_dir": str(compose_dir),
        "legacy": {"project_prefix": "old_", "update_processes": ["{local_bin}/old-update"]},
        "env": {"GLOBAL_CACHE": "{cache_dir}/shared"},
        "stacks": {
            "search-rag": {
                "enabled": True,
                "compose_file": "{config_dir}/custom-rag.yaml",
                "env_file": "{config_dir}/rag.env",
                "deploy_hook": ["{local_bin}/my-hook"],
                "env": {"SETTINGS": "{config_dir}/settings.yml"},
                "file_projections": [
                    {"source": "{config_dir}/settings.yml", "target_rel": "projected/search-rag/settings.yml"},
                ],
                "secret_projections": [
                    {
                        "secret": {"name": "cpa", "source": "dotenv_key", "location": "{config_dir}/cpa.env",
                                   "key": "CPA_API_KEY"},
                        "target_dir": "search-rag/cpa-key",
                        "filename": "cpa.env",
                        "dotenv_key": "CPA_API_KEY",
                    }
                ],
            }
        },
    }))
    home = tmp_path / "home"
    view = load_config_view(cfg)
    resolved = resolve_profile(view, home=home, environ={}, readlink=lambda p: "/x")
    assert resolved.data_root == home / "state" / "docker-data"
    assert resolved.settings.legacy.project_prefix == "old_"
    assert resolved.settings.legacy.update_processes == [str(home / ".local" / "bin" / "old-update")]
    assert resolved.settings.env["GLOBAL_CACHE"] == str(home / "cache" / "shared")
    rag = resolved.stack("search-rag")
    assert rag.compose_file == custom_compose.resolve()
    assert rag.env_file == cfg_dir.resolve() / "rag.env"
    assert rag.deploy_hook == [str(home / ".local" / "bin" / "my-hook")]
    assert rag.env["SETTINGS"] == str(cfg_dir.resolve() / "settings.yml")
    assert any(p.source == str(cfg_dir.resolve() / "settings.yml") for p in rag.file_projections)
    assert rag.secret_projections[0].secret.location == str(cfg_dir.resolve() / "cpa.env")


def test_docker_cleanup_is_a_daily_background_launch_agent(tmp_path, monkeypatch):
    import plistlib
    from mpcore.launchd import render_plist_bytes
    from mpcli.manifest import load_profile
    from mpcli.plugins import resolve_profile_plugins

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    package_dir = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(package_dir.parents[1]))
    config = tmp_path / "profiles" / "test.json"
    config.parent.mkdir()
    state_dir = tmp_path / "state"
    anchor_app = tmp_path / "Test Anchor.app"
    anchor = anchor_app / "Contents/MacOS/test-anchor"
    config.write_text(json.dumps({
        "state_dir": str(state_dir),
        "cache_dir": str(tmp_path / "cache"),
        "host": {"anchor": {"app_path": str(anchor_app), "executable_name": anchor.name}},
        "enabled_modules": ["containers"],
        "plugins": [{"name": "mactrl-docker", "source": f"path:{package_dir}", "module": "containers"}],
    }))
    profile = load_profile(config, export_env=False)
    label = "org.macos-platform.docker-cleanup"
    entry = next(e for e in resolve_profile_plugins(profile).services if e.spec.label == label)
    assert entry.owner == "mactrl-docker" and entry.anchored is True
    assert profile.service_modules[label] == "containers"
    spec = next(service for service in profile.services if service.label == label)
    assert spec.domain == "gui" and spec.plist_dir == str(home / "Library/LaunchAgents")
    plist = plistlib.loads(render_plist_bytes(spec))
    assert plist["ProgramArguments"] == [
        str(anchor), "--once", "--", str(home / ".local/bin/mactrl-docker"), "--config",
        str(config.parent / "../containers/stacks.yaml"), "cleanup", "--light", "--if-running",
        "--update-lock", str(state_dir / "machine/update.lock"),
    ]
    assert plist["StartInterval"] == 86400 and plist["ProcessType"] == "Background"
    assert plist["RunAtLoad"] is False and plist["KeepAlive"] is False
    assert plist["StandardOutPath"] == plist["StandardErrorPath"] == str(home / "Library/Logs/mactrl-docker-cleanup.log")
    env = plist["EnvironmentVariables"]
    assert env["HOME"] == str(home) and env["LANG"] == "en_US.UTF-8" and env["MACTRL_STATE_DIR"] == str(state_dir)
    assert env["PATH"].split(":")[0] == str(home / ".local/bin")
    assert str(home / ".orbstack/bin") in env["PATH"].split(":")


def test_d17_uninstall_subcommand_stops_managed_stacks_and_supports_dry_run(tmp_path):
    """P1-19 / D-17: mactrl-docker uninstall stops managed stacks cleanly and plugin manifest declares it."""
    import yaml

    plugin_manifest = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / "mactrl-plugin.yaml").read_text(encoding="utf-8")
    )
    assert plugin_manifest["uninstall"] == [
        ["mactrl-docker", "--config", "{vars.docker_config}", "uninstall"]
    ]

    cfg = _write_stacks_yaml(tmp_path, GATEWAY)

    # Dry-run plans stopping deployed stacks without executing compose down.
    fake_dry = FakeDocker(responder(tmp_path / "state" / "containers", deployed=("gateway",)))
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "uninstall", "--dry-run", "--json"], fake_dry)
    assert code == 0 and not err
    dry_payload = json.loads(out)
    assert dry_payload["ok"] is True and dry_payload["dry_run"] is True
    assert any(s["name"] == "down:gateway" and s["status"] == "planned" for s in dry_payload["steps"])
    assert not fake_dry.matching(lambda argv: is_compose(argv, "down"))

    # Live uninstall stops deployed stacks and any stray mactrl-* projects cleanly.
    deployed_live = {"gateway"}
    base_live = responder(tmp_path / "state" / "containers", deployed=("gateway",))

    def live_respond(argv):
        if is_compose(argv, "down"):
            for item in argv:
                if item.startswith("--project-name=mactrl-"):
                    deployed_live.discard(item.split("mactrl-", 1)[1])
            return None
        if argv[3:4] == ["ps"] and any(a.startswith("label=com.docker.compose.project=mactrl-") for a in argv):
            project = next(a for a in argv if a.startswith("label=com.docker.compose.project=")).split("mactrl-", 1)[1]
            return b"abc123abc123\n" if project in deployed_live else b""
        return base_live(argv)

    fake_live = FakeDocker(live_respond)
    code, out, err = _run_cli(tmp_path, ["--config", str(cfg), "uninstall", "--json"], fake_live)
    assert code == 0 and not err, (code, out, err)
    live_payload = json.loads(out)
    assert live_payload["ok"] is True and live_payload["dry_run"] is False
    assert any(s["name"] == "down:gateway" and s["status"] == "changed" for s in live_payload["steps"])
    assert fake_live.matching(lambda argv: is_compose(argv, "down") and "--project-name=mactrl-gateway" in argv)
    assert fake_live.matching(lambda argv: is_compose(argv, "down") and "--project-name=mactrl-retired" in argv)

