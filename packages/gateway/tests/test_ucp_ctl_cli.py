"""Standalone ``ucp-ctl`` CLI profile loading, CPA parity, and wrapper manifest tests."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from mpgateway import commands as gw_commands
from mpgateway import manifest as gw_manifest
from mpgateway.cpa import cpa_chores, cpa_fingerprint, cpa_sync, phases as cpa_phases
from mpgateway.features import agy_gate
from mpgateway.features.record import SyncOutcome


def _write_profile(
    tmp_path: Path,
    *,
    state_dir: str = "{home}/state-test",
    cache_dir: str = "{home}/cache-test",
    include_host: bool = True,
    service_module: str | None = "integrations",
) -> tuple[Path, Path]:
    host_dir = tmp_path / "host"
    host_dir.mkdir(exist_ok=True)
    if include_host:
        (host_dir / "host.yaml").write_text(
            "anchor:\n"
            '  app_path: "{home}/Applications/Test Host.app"\n'
            "  executable_name: test-host\n",
            encoding="utf-8",
        )
    plist_dir = tmp_path / "LaunchAgents"
    plist_dir.mkdir(exist_ok=True)
    profile = tmp_path / "profile.yaml"
    mod_block = (
        f"service_modules:\n  org.macos-platform.cpa-overrides: {service_module}\n"
        if service_module
        else ""
    )
    profile.write_text(
        f'state_dir: "{state_dir}"\n'
        f'cache_dir: "{cache_dir}"\n'
        "enabled_modules:\n"
        "  - integrations\n"
        "machine:\n"
        "  host_dir: host\n"
        "services:\n"
        "  - label: org.macos-platform.cpa-overrides\n"
        "    program_arguments:\n"
        '      - "{local_bin}/ucp-cpa-overrides"\n'
        '      - "--agent"\n'
        "    environment_variables:\n"
        '      BREW_PREFIX: "{brew_prefix}"\n'
        '      PROFILE_DIR: "{profile_dir}"\n'
        '      STATE: "{state_dir}"\n'
        '      CACHE: "{cache_dir}"\n'
        f"    plist_dir: {plist_dir}\n"
        f"{mod_block}",
        encoding="utf-8",
    )
    return profile, plist_dir


def test_service_bundle_expands_templates_loads_host_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_path, _ = _write_profile(tmp_path)
    monkeypatch.setenv("MACOS_PLATFORM_BREW_PREFIX", "/custom/brew")
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)

    prof = gw_commands.load_service_profile_bundle(profile_path)
    assert prof is not None
    home = str(Path.home())
    assert prof.state_dir == f"{home}/state-test"
    assert prof.cache_dir == f"{home}/cache-test"
    assert len(prof.services) == 1
    svc = prof.services[0]
    assert svc.label == "org.macos-platform.cpa-overrides"
    assert svc.program_arguments == [f"{home}/.local/bin/ucp-cpa-overrides", "--agent"]
    assert svc.environment_variables["BREW_PREFIX"] == "/custom/brew"
    assert svc.environment_variables["PROFILE_DIR"] == str(tmp_path)
    assert svc.environment_variables["STATE"] == f"{home}/state-test"
    assert svc.environment_variables["CACHE"] == f"{home}/cache-test"
    assert prof.host is not None
    assert prof.host.anchor.executable == Path(f"{home}/Applications/Test Host.app/Contents/MacOS/test-host")

    # MACTRL_PROFILE takes precedence over MACCTL_PROFILE when no explicit path is passed.
    other = tmp_path / "other.yaml"
    other.write_text('state_dir: "/tmp/other-state"\ncache_dir: "/tmp/other-cache"\nservices: []\n', encoding="utf-8")
    monkeypatch.setenv("MACCTL_PROFILE", str(other))
    assert gw_commands.load_service_profile_bundle().state_dir == "/tmp/other-state"
    monkeypatch.setenv("MACTRL_PROFILE", str(profile_path))
    assert gw_commands.load_service_profile_bundle().state_dir == f"{home}/state-test"


@pytest.mark.parametrize(
    ("suffix", "doc"),
    [
        ("yaml", 'containers:\n  gateway:\n    settings_dir: "{profile_dir}/settings"\n    cpa_settings: cpa.yaml\n'),
        ("json", '{"containers":{"gateway":{"settings_dir":"{profile_dir}/settings","cpa_settings":"cpa.yaml"}}}'),
        ("toml", '[containers.gateway]\nsettings_dir = "{profile_dir}/settings"\ncpa_settings = "cpa.yaml"\n'),
    ],
)
def test_ucp_ctl_container_projection_and_missing_host(tmp_path, monkeypatch, suffix, doc):
    profile = tmp_path / f"profile.{suffix}"
    profile.write_text(doc)
    (tmp_path / "cpa.yaml").write_text("cpa_conf: conf.yaml\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("MPGATEWAY_SETTINGS_DIR", raising=False)
    seen = []
    monkeypatch.setitem(gw_commands._SYNCS, "codex-features", lambda path, **_: seen.append(path) or SyncOutcome("ok", True))
    assert gw_commands.main(["--profile", str(profile), "codex-features", "--check"]) == 0
    assert seen == [tmp_path / "settings" / "codex-features.json"]
    bundle = gw_commands.load_service_profile_bundle(profile)
    assert bundle.host.anchor.executable == tmp_path / "home/Applications/Workspace Host.app/Contents/MacOS/workspace-host"
    assert gw_commands.resolve_cpa_settings(bundle, env={}).cpa_conf == tmp_path / "conf.yaml"


def test_wrapper_manifest_bypasses_profile_loader(tmp_path, monkeypatch, capsys):
    def unexpected_load(*args, **kwargs):
        pytest.fail("Wrapper discovery must not load a profile")

    monkeypatch.setattr(gw_commands, "load_service_profile_bundle", unexpected_load)
    for flags in ([], ["--profile", str(tmp_path / "missing.yaml")], ["claude-features"]):
        assert gw_commands.main([*flags, "--wrapper-manifest"]) == 0
        assert json.loads(capsys.readouterr().out) == gw_manifest.wrapper_manifest()


def test_ucp_ctl_settings_dir_resolution_and_feature_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings_dir = tmp_path / "gw-settings"
    settings_dir.mkdir()
    cpa_dir = tmp_path / "cpa-dir"
    cpa_dir.mkdir()
    cpa_file = cpa_dir / "cpa.yaml"
    cpa_file.write_text("{}\n", encoding="utf-8")

    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MPGATEWAY_SETTINGS_DIR", raising=False)
    monkeypatch.delenv("MPGATEWAY_CPA_SETTINGS", raising=False)

    # 1. Explicit --settings-dir wins for all feature sync commands.
    seen: list[tuple[str, Path, bool]] = []

    def _fake_sync(name: str):
        def _run(path: Path, *, binary: Any = None, check: bool = False, **kwargs: Any) -> SyncOutcome:
            seen.append((name, path, check))
            return SyncOutcome("ok", True, f"synced {path.name}", exit_code=0)

        return _run

    monkeypatch.setattr(
        gw_commands,
        "_SYNCS",
        {cmd: _fake_sync(cmd) for cmd in ("claude-features", "agy-features", "codex-features", "model-context")},
    )

    for cmd in ("claude-features", "agy-features", "codex-features", "model-context"):
        extra = ["--skip-gate"] if cmd in ("claude-features", "agy-features") else []
        rc = gw_commands.main(["--settings-dir", str(settings_dir), cmd, "--check", *extra])
        assert rc == 0
    assert seen == [
        ("claude-features", settings_dir / "claude-code-features.json", True),
        ("agy-features", settings_dir / "agy-features.json", True),
        ("codex-features", settings_dir / "codex-features.json", True),
        ("model-context", settings_dir / "model-context.json", True),
    ]

    # 2. MPGATEWAY_SETTINGS_DIR works without --settings-dir.
    seen.clear()
    monkeypatch.setenv("MPGATEWAY_SETTINGS_DIR", str(settings_dir))
    assert gw_commands.main(["codex-features", "--check"]) == 0
    assert seen == [("codex-features", settings_dir / "codex-features.json", True)]

    # 3. Parent of MPGATEWAY_CPA_SETTINGS is used as fallback when no explicit dir or profile settings dir exists.
    seen.clear()
    monkeypatch.delenv("MPGATEWAY_SETTINGS_DIR", raising=False)
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cpa_file))
    assert gw_commands.main(["model-context", "--check"]) == 0
    assert seen == [("model-context", cpa_dir / "model-context.json", True)]

    # 4. agy-gate receives resolved settings_dir from --settings-dir.
    gate_dirs: list[Path | None] = []
    monkeypatch.setattr(agy_gate, "main", lambda argv, *, settings_dir=None: gate_dirs.append(settings_dir) or 0)
    assert gw_commands.main(["--settings-dir", str(settings_dir), "agy-gate", "--quiet-ok"]) == 0
    assert gate_dirs == [settings_dir]
    capsys.readouterr()


def test_ucp_ctl_cpa_overrides_service_install_uninstall_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    profile_path, _ = _write_profile(tmp_path, state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"))
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\n", encoding="utf-8")
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(f"cpa_conf: {conf}\ncpa_auth_dir: {auth_dir}\n", encoding="utf-8")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))

    calls: list[tuple[str, str, bool, int]] = []
    monkeypatch.setattr(
        gw_commands,
        "install_cpa_service",
        lambda profile, suffix, check=False: calls.append(("install", suffix, check, len(profile.services)))
        or ("changed", "installed"),
    )
    monkeypatch.setattr(
        gw_commands,
        "uninstall_cpa_service",
        lambda profile, suffix: calls.append(("uninstall", suffix, False, len(profile.services)))
        or ("changed", "removed"),
    )
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "install", "--check"]) == 0
    # P1-08 (S-53): --check does NOT write the WatchPaths declaration file.
    seeded_decl = tmp_path / "state" / "cpa" / "cpa-upstream-overrides.json"
    assert not seeded_decl.exists()
    # Real install seeds a valid minimal overrides document before installing the LaunchAgent.
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "install"]) == 0
    assert seeded_decl.is_file()
    from mpgateway.cpa import cpa_overrides as _cpa_ov

    assert _cpa_ov.validate(json.loads(seeded_decl.read_text(encoding="utf-8"))) == {"overrides": {}}
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "uninstall"]) == 0
    assert calls == [
        ("install", "cpa-overrides", True, 1),
        ("install", "cpa-overrides", False, 1),
        ("uninstall", "cpa-overrides", False, 1),
    ]

    status_calls: list[list[str]] = []
    monkeypatch.setattr(cpa_sync, "main", lambda argv: status_calls.append(list(argv)) or 0)
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "status"]) == 0
    assert status_calls and status_calls[0][0] == "status" and "--conf" in status_calls[0]
    capsys.readouterr()

    # S-53: missing auth_dir gracefully skips cpa-overrides install (exit 0) without calling install_cpa_service.
    calls.clear()
    cfg_missing = tmp_path / "cpa-missing-auth.yaml"
    cfg_missing.write_text(f"cpa_conf: {conf}\ncpa_auth_dir: {tmp_path / 'does-not-exist'}\n", encoding="utf-8")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg_missing))
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "install"]) == 0
    assert calls == []
    assert "no CPA account directory" in capsys.readouterr().out


def test_ucp_ctl_cpa_overrides_calls_phase_with_restart_dry_run_and_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\n", encoding="utf-8")
    brew_prefix = tmp_path / "brew"
    v1 = brew_prefix / "Cellar" / "cliproxyapi" / "8.1.0"
    v2 = brew_prefix / "Cellar" / "cliproxyapi" / "8.2.0"
    v1.mkdir(parents=True)
    v2.mkdir(parents=True)
    (brew_prefix / "opt").mkdir()
    link = brew_prefix / "opt" / "cliproxyapi"
    link.symlink_to(v2)

    state_root = tmp_path / "state"
    ver_record = state_root / "cpa" / "cliproxyapi-version.json"
    ver_record.parent.mkdir(parents=True)
    ver_record.write_text(json.dumps({"version": "8.1.0"}) + "\n", encoding="utf-8")

    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(
        f"cpa_conf: {conf}\n"
        f"cpa_auth_dir: {tmp_path / 'auth'}\n"
        f"cpa_declaration: {tmp_path / 'decl.json'}\n"
        f"cpa_status: {tmp_path / 'status.json'}\n"
        f"cpa_policy: {tmp_path / 'policy.json'}\n"
        f"homebrew_prefix: {brew_prefix}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.setenv("MPGATEWAY_STATE_DIR", str(state_root))
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)

    restarted: list[tuple[str, str]] = []
    monkeypatch.setattr(cpa_chores, "restart_service", lambda brew, svc="cliproxyapi": restarted.append((brew, svc)))

    # --dry-run does NOT restart cliproxyapi, and --json outputs structured JSON.
    assert gw_commands.main(["cpa-overrides", "--dry-run", "--json"]) == 0
    dry_doc = json.loads(capsys.readouterr().out)
    assert dry_doc["status"] in ("ok", "changed")
    assert restarted == []

    # Normal run restarts cliproxyapi after version upgrade and emits JSON when --json is passed.
    assert gw_commands.main(["cpa-overrides", "--json"]) == 0
    live_doc = json.loads(capsys.readouterr().out)
    assert live_doc["status"] == "changed"
    assert any("restarted cliproxyapi" in a for a in live_doc["actions"])
    assert len(restarted) == 1 and restarted[0][1] == "cliproxyapi"

    # --agent bypasses phase restart and invokes cpa_sync.main directly.
    agent_calls: list[list[str]] = []
    monkeypatch.setattr(cpa_sync, "main", lambda argv: agent_calls.append(list(argv)) or 0)
    assert gw_commands.main(["cpa-overrides", "--agent"]) == 0
    assert agent_calls and "--agent" in agent_calls[0]


def test_cpa_sync_agent_mode_respects_mpgateway_cpa_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "custom.conf"
    auth = tmp_path / "custom-auth"
    decl = tmp_path / "custom-decl.json"
    status = tmp_path / "custom-status.json"
    policy = tmp_path / "custom-policy.json"
    mgmt = tmp_path / "custom-mgmt.env"
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(
        f"cpa_conf: {conf}\n"
        f"cpa_auth_dir: {auth}\n"
        f"cpa_declaration: {decl}\n"
        f"cpa_status: {status}\n"
        f"cpa_policy: {policy}\n"
        f"cpa_management_env: {mgmt}\n"
        "cpa_logs_max_total_size_mb: 128\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.delenv("CPA_CONF", raising=False)
    monkeypatch.delenv("CPA_AUTH_DIR", raising=False)

    parsed = cpa_sync.build_parser().parse_args(["--agent"])
    assert parsed.agent is True
    assert Path(parsed.conf) == conf
    assert Path(parsed.auth_dir) == auth
    assert Path(parsed.declaration) == decl
    assert Path(parsed.status_file) == status
    assert Path(parsed.policy) == policy
    assert Path(parsed.management_env) == mgmt
    assert parsed.logs_max_total_size_mb == 128


def test_ucp_ctl_cpa_runs_respawn_before_fingerprint_and_retries_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\n", encoding="utf-8")
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(f"cpa_conf: {conf}\ncpa_auth_dir: {tmp_path / 'auth'}\n", encoding="utf-8")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)

    # Create an executable fake claude-session-supervisor that fails on call 1 and succeeds on call 2.
    marker = tmp_path / "respawn.count"
    events_log = tmp_path / "events.log"
    sup = tmp_path / "claude-session-supervisor"
    sup.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"m = Path({str(marker)!r})\n"
        f"ev = Path({str(events_log)!r})\n"
        "n = int(m.read_text()) + 1 if m.exists() else 1\n"
        "m.write_text(str(n))\n"
        "with ev.open('a') as fh:\n"
        "    fh.write(f'respawn:{n}:{sys.argv[1:]}\\n')\n"
        "sys.exit(1 if n == 1 else 0)\n",
        encoding="utf-8",
    )
    sup.chmod(sup.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(gw_commands, "_find_session_supervisor", lambda: str(sup))
    monkeypatch.setattr(
        cpa_phases,
        "run_fingerprint_step",
        lambda settings, *, dry_run, extra_args=(): (
            events_log.open("a").write("fingerprint\n")
            and None
            or {"status": "ok", "message": "", "actions": [], "warnings": [], "exit_code": 0}
        ),
    )
    monkeypatch.setattr(
        cpa_phases,
        "run_sweep_leftovers_phase",
        lambda profile, *, dry_run: (
            events_log.open("a").write("sweep\n")
            and None
            or {"status": "ok", "message": "", "actions": [], "warnings": [], "exit_code": 0}
        ),
    )

    assert gw_commands.main(["cpa"]) == 0
    lines = events_log.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "respawn:1:['respawn']",
        "fingerprint",
        "respawn:2:['respawn']",
        "sweep",
    ]

    # When the first respawn succeeds, it is NOT retried after fingerprint.
    events_log.write_text("", encoding="utf-8")
    marker.write_text("10", encoding="utf-8")
    assert gw_commands.main(["cpa"]) == 0
    lines2 = events_log.read_text(encoding="utf-8").splitlines()
    assert lines2 == [
        "respawn:11:['respawn']",
        "fingerprint",
        "sweep",
    ]


def test_wrapper_manifest_wiring_and_phase_ordering() -> None:
    wm = gw_manifest.wrapper_manifest()
    phases = {p["name"]: p for p in wm["phases"]}

    expected_order = [
        "claude-features",
        "agy-features",
        "agy-gate",
        "codex-features",
        "model-context",
        "cpa-overrides-agent",
        "cpa-overrides",
        "cpa-session",
        "cpa-fingerprint",
        "cpa-sweep-leftovers",
    ]
    assert [p["name"] for p in wm["phases"]] == expected_order

    for name, phase in phases.items():
        assert phase["env"] == {"MPGATEWAY_CPA_SETTINGS": "{cpa_settings}"}
        assert "--profile" in phase["argv"] and "{profile}" in phase["argv"]
        if name == "cpa-overrides-agent":
            assert phase["argv"] == ["ucp-ctl", "--profile", "{profile}", "cpa-overrides", "install"]
        else:
            assert "--settings-dir" in phase["argv"] and "{gateway_settings_dir}" in phase["argv"]

    # Chaining anchors (list form, soft edges): feature extractors run after node and before
    # docker/services, because compose bind-mounts their outputs; the CPA chain runs after services.
    extractors, cpa_chain = expected_order[:5], expected_order[5:]
    assert phases["claude-features"]["after"] == ["node"]
    assert phases["cpa-overrides-agent"]["after"] == ["services", "model-context"]
    assert "--skip-gate" in phases["claude-features"]["argv"]
    assert "--skip-gate" in phases["agy-features"]["argv"]
    assert phases["cpa-fingerprint"]["dry_run_args"] == ["--dry-run"]
    for chain in (extractors, cpa_chain):
        for prev_name, next_name in zip(chain, chain[1:]):
            assert phases[next_name]["after"][0] == prev_name
    for name in extractors:
        assert phases[name]["before"] == ["docker", "services", "restart-stale"]
    for name in cpa_chain:
        assert phases[name]["before"] == ["restart-stale"]

    # Check wrapper commands all pass --profile, --settings-dir, and MPGATEWAY_CPA_SETTINGS.
    for cmd_name, cmd in wm["commands"].items():
        assert cmd["env"] == {"MPGATEWAY_CPA_SETTINGS": "{cpa_settings}"}, cmd_name
        assert "--profile" in cmd["argv"] and "{profile}" in cmd["argv"], cmd_name
        assert "--settings-dir" in cmd["argv"] and "{gateway_settings_dir}" in cmd["argv"], cmd_name
    assert "--skip-gate" not in wm["commands"]["claude-features"]["argv"]
    assert "--skip-gate" not in wm["commands"]["agy-features"]["argv"]


def test_ucp_ctl_cpa_help_and_unknown_flags_have_zero_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)
    monkeypatch.delenv("MPGATEWAY_CPA_SETTINGS", raising=False)

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("side effect executed during --help or invalid flag parsing")

    monkeypatch.setattr(cpa_chores, "main", _boom)
    monkeypatch.setattr(cpa_chores, "restart_if_changed", _boom)
    monkeypatch.setattr(cpa_fingerprint, "run", _boom)
    monkeypatch.setattr(cpa_sync, "main", _boom)
    monkeypatch.setattr(cpa_sync, "run", _boom)
    monkeypatch.setattr(cpa_phases, "run_fingerprint_step", _boom)
    monkeypatch.setattr(cpa_phases, "run_cpa_overrides_phase", _boom)
    monkeypatch.setattr(cpa_phases, "run_sweep_leftovers_phase", _boom)
    monkeypatch.setattr(gw_commands, "_find_session_supervisor", _boom)
    monkeypatch.setattr(gw_commands, "install_cpa_service", _boom)
    monkeypatch.setattr(gw_commands, "uninstall_cpa_service", _boom)

    help_cases = [
        (["cpa", "--help"], "usage: ucp-ctl cpa"),
        (["cpa", "-h"], "usage: ucp-ctl cpa"),
        (["cpa", "fingerprint", "--help"], "usage: ucp-ctl cpa fingerprint"),
        (["cpa", "fingerprint", "-h"], "usage: ucp-ctl cpa fingerprint"),
        (["cpa-overrides", "--help"], "usage: ucp-ctl cpa-overrides"),
        (["cpa-overrides", "-h"], "usage: ucp-ctl cpa-overrides"),
        (["cpa-overrides", "install", "--help"], "usage: ucp-ctl cpa-overrides install"),
        (["cpa-overrides", "uninstall", "--help"], "usage: ucp-ctl cpa-overrides uninstall"),
        (["cpa-sweep-leftovers", "--help"], "usage: ucp-ctl cpa-sweep-leftovers"),
        (["cpa-sweep-leftovers", "-h"], "usage: ucp-ctl cpa-sweep-leftovers"),
    ]
    for argv, expected in help_cases:
        rc = gw_commands.main(argv)
        captured = capsys.readouterr()
        assert rc == 0, (argv, captured)
        assert expected in captured.out, (argv, captured.out)
        assert captured.err == "", (argv, captured.err)

    invalid_cases = [
        ["cpa", "--bogus-flag"],
        ["cpa", "unknown-subcmd"],
        ["cpa", "fingerprint", "--bogus-flag"],
        ["cpa-overrides", "--bogus-flag"],
        ["cpa-overrides", "install", "--bogus-flag"],
        ["cpa-overrides", "uninstall", "--bogus-flag"],
        ["cpa-sweep-leftovers", "--bogus-flag"],
    ]
    for argv in invalid_cases:
        rc = gw_commands.main(argv)
        captured = capsys.readouterr()
        assert rc == 2, (argv, captured)
        assert captured.err, (argv, captured)


def test_cpa_state_dir_and_brew_prefix_honor_mactrl_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from mpgateway.cpa import state_dir as cpa_state_dir

    home = tmp_path / "home"
    mactrl_state = tmp_path / "mactrl-state"
    gw_state = tmp_path / "gw-state"
    claude_state = tmp_path / "claude-state"

    assert cpa_state_dir({"HOME": str(home)}) == home / "Library" / "Application Support" / "mactrl"
    assert cpa_state_dir({"HOME": str(home), "MACTRL_STATE_DIR": str(mactrl_state)}) == mactrl_state
    assert cpa_state_dir({
        "HOME": str(home),
        "MACTRL_STATE_DIR": str(mactrl_state),
        "MPCLAUDE_STATE_DIR": str(claude_state),
    }) == claude_state
    assert cpa_state_dir({
        "HOME": str(home),
        "MACTRL_STATE_DIR": str(mactrl_state),
        "MPCLAUDE_STATE_DIR": str(claude_state),
        "MPGATEWAY_STATE_DIR": str(gw_state),
    }) == gw_state

    # run_cpa_overrides_phase writes cliproxyapi-version.json under profile.state_dir/cpa/
    seen_records: list[Path] = []
    monkeypatch.setattr(cpa_chores, "restart_if_changed", lambda _p, rec, **_kw: (seen_records.append(rec), "unchanged")[1])
    monkeypatch.setattr(cpa_sync, "run", lambda _parsed, **_kw: 0)
    profile = SimpleNamespace(state_dir=str(mactrl_state), services=[], containers=None, machine=None)
    res = cpa_phases.run_cpa_overrides_phase(profile, dry_run=False)
    assert res["status"] in ("ok", "changed")
    assert seen_records == [mactrl_state / "cpa" / "cliproxyapi-version.json"]

    profile_path, _ = _write_profile(tmp_path)
    bundle = gw_commands.load_service_profile_bundle(profile_path, env={
        "MACTRL_BREW_PREFIX": "/custom/mactrl",
        "MACOS_PLATFORM_BREW_PREFIX": "/custom/legacy",
        "HOMEBREW_PREFIX": "/custom/hb",
    })
    assert bundle.services[0].environment_variables["BREW_PREFIX"] == "/custom/mactrl"


def test_ucp_ctl_cpa_fingerprint_dry_run_and_overrides_invalid_args_before_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text("config-version: 8\n", encoding="utf-8")
    cfg = tmp_path / "cpa.yaml"
    cfg.write_text(f"cpa_conf: {conf}\ncpa_auth_dir: {tmp_path / 'auth'}\n", encoding="utf-8")
    monkeypatch.setenv("MPGATEWAY_CPA_SETTINGS", str(cfg))
    monkeypatch.delenv("MACTRL_PROFILE", raising=False)
    monkeypatch.delenv("MACCTL_PROFILE", raising=False)

    monkeypatch.setattr(
        cpa_fingerprint,
        "run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cpa_fingerprint.run must not run in dry-run")),
    )
    for flag in ("--dry-run", "--check"):
        assert gw_commands.main(["cpa", "fingerprint", flag]) == 0
        captured = capsys.readouterr()
        assert "skipped in a dry run" in captured.out

    # Direct run_fingerprint_step also respects --dry-run / --check in extra_args and rejects invalid flags.
    settings = gw_commands.resolve_cpa_settings(None)
    res_dry = cpa_phases.run_fingerprint_step(settings, dry_run=False, extra_args=["--dry-run"])
    assert res_dry["status"] == "ok" and "skipped in a dry run" in res_dry["message"]
    res_bad = cpa_phases.run_fingerprint_step(settings, dry_run=False, extra_args=["--bogus"])
    assert res_bad["status"] == "failed" and res_bad["exit_code"] == 2

    # run_cpa_overrides_phase validates extra_args BEFORE restarting cliproxyapi.
    monkeypatch.setattr(
        cpa_chores,
        "restart_if_changed",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not restart on invalid args")),
    )
    res_ovr = cpa_phases.run_cpa_overrides_phase(None, dry_run=False, extra_args=["--bogus"])
    assert res_ovr["status"] == "failed" and res_ovr["exit_code"] == 2


def test_cpa_overrides_install_retires_legacy_agent_before_bootstrapping_new_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from mpcore.process import ProcessResult
    from mpgateway.cpa import install_cpa_service

    plist_dir = tmp_path / "LaunchAgents"
    plist_dir.mkdir()
    legacy_label = "com.local.cpa-overrides"
    new_label = "org.macos-platform.cpa-overrides"
    legacy_plist = plist_dir / f"{legacy_label}.plist"
    legacy_plist.write_text("<?xml version=\"1.0\"?><plist version=\"1.0\"><dict/></plist>\n", encoding="utf-8")

    profile_path = tmp_path / "profile.yaml"
    profile_path.write_text(
        'state_dir: "{home}/state-cpa"\n'
        'cache_dir: "{home}/cache-cpa"\n'
        "enabled_modules:\n"
        "  - gateway\n"
        "service_modules:\n"
        f"  {new_label}: gateway\n"
        "service_retired_labels:\n"
        f"  {new_label}:\n"
        f"    - {legacy_label}\n"
        "services:\n"
        f"  - label: {new_label}\n"
        "    program_arguments:\n"
        '      - "{local_bin}/ucp-cpa-overrides"\n'
        '      - "--agent"\n'
        "    environment_variables:\n"
        '      STATE_DIR: "{state_dir}"\n'
        '      PROFILE_DIR: "{profile_dir}"\n'
        f"    plist_dir: {plist_dir}\n",
        encoding="utf-8",
    )

    profile = gw_commands.load_service_profile_bundle(profile_path)
    assert profile is not None
    assert profile.service_retired_labels == {new_label: [legacy_label]}
    home_str = str(Path.home())
    assert profile.services[0].program_arguments == [f"{home_str}/.local/bin/ucp-cpa-overrides", "--agent"]
    assert profile.services[0].environment_variables["STATE_DIR"] == f"{home_str}/state-cpa"
    assert profile.services[0].environment_variables["PROFILE_DIR"] == str(tmp_path.resolve())

    loaded: set[str] = {legacy_label}
    events: list[tuple[str, str]] = []

    def fake_launchctl(argv: Any) -> ProcessResult:
        cmd = list(argv)
        action = cmd[1]
        if action == "print":
            label = cmd[2].split("/", 2)[-1]
            if label in loaded:
                return ProcessResult(
                    argv=cmd,
                    returncode=0,
                    stdout=(
                        "state = running\n"
                        "pid = 1234\n"
                        "\targuments = {\n"
                        f"\t\t{home_str}/.local/bin/ucp-cpa-overrides\n"
                        "\t\t--agent\n"
                        "\t}\n"
                    ).encode(),
                    stderr=b"",
                    timed_out=False,
                    duration_ms=0.0,
                )
            return ProcessResult(
                argv=cmd,
                returncode=113,
                stdout=b"",
                stderr=b"Could not find service",
                timed_out=False,
                duration_ms=0.0,
            )
        if action == "bootout":
            label = cmd[2].split("/", 2)[-1]
            events.append(("bootout", label))
            loaded.discard(label)
            return ProcessResult(argv=cmd, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)
        if action == "bootstrap":
            label = Path(cmd[3]).stem
            events.append(("bootstrap", label))
            loaded.add(label)
            return ProcessResult(argv=cmd, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)
        if action == "kickstart":
            label = cmd[-1].split("/", 2)[-1]
            events.append(("kickstart", label))
            return ProcessResult(argv=cmd, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)
        raise AssertionError(f"unexpected launchctl argv: {cmd}")

    # Dry-run reports pending retirement and install without mutating anything.
    dry_status, dry_msg = install_cpa_service(profile, "cpa-overrides", check=True, runner=fake_launchctl)
    assert dry_status == "changed"
    assert legacy_label in dry_msg
    assert legacy_plist.exists() and legacy_label in loaded and new_label not in loaded and events == []

    # Live install retires com.local.cpa-overrides BEFORE bootstrapping org.macos-platform.cpa-overrides.
    status, msg = install_cpa_service(profile, "cpa-overrides", check=False, runner=fake_launchctl)
    assert status == "changed", msg
    assert legacy_label in msg and new_label in msg
    assert not legacy_plist.exists()
    assert (plist_dir / f"{new_label}.plist").is_file()
    assert loaded == {new_label}
    bootout_idx = events.index(("bootout", legacy_label))
    bootstrap_idx = events.index(("bootstrap", new_label))
    assert bootout_idx < bootstrap_idx

    # Also verify CLI command path (`ucp-ctl --profile ... cpa-overrides install`) passes retired labels through.
    legacy_plist.write_text("<?xml version=\"1.0\"?><plist version=\"1.0\"><dict/></plist>\n", encoding="utf-8")
    loaded.add(legacy_label)
    events.clear()
    monkeypatch.setattr(
        gw_commands,
        "install_cpa_service",
        lambda prof, suffix, check=False: install_cpa_service(prof, suffix, check=check, runner=fake_launchctl),
    )
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "install"]) == 0
    assert not legacy_plist.exists()
    assert ("bootout", legacy_label) in events
    capsys.readouterr()


def test_s49_ucp_ctl_profile_plugins_vars_cpa_settings_and_cpa_keys_without_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """S-49: standalone ucp-ctl --profile resolves plugins[].vars.cpa_settings & forwards settings to cpa-keys."""
    cfg_root = tmp_path / "cfg"
    profiles_dir = cfg_root / "profiles"
    gateway_dir = cfg_root / "gateway"
    specs_dir = cfg_root / "claude" / "cpa"
    state_dir = tmp_path / "state"
    gw_settings_dir = state_dir / "gateway" / "settings"
    data_root = tmp_path / "containers"
    for d in (profiles_dir, gateway_dir, specs_dir, gw_settings_dir, data_root / "aistudio2api", tmp_path / "auth"):
        d.mkdir(parents=True)

    conf = tmp_path / "cliproxyapi.conf"
    conf.write_text(
        "config-version: 8\n"
        "api-keys:\n"
        "    codex: []\n"
        "    claude: []\n",
        encoding="utf-8",
    )
    decl = tmp_path / "decl.json"
    decl.write_text(json.dumps({"overrides": {}}), encoding="utf-8")
    status_file = tmp_path / "status.json"
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({"providers": {}}), encoding="utf-8")
    (specs_dir / "aistudio-group.json").write_text(
        json.dumps({"base_url": "http://127.0.0.1:2048", "levels": ["low", "max"], "models": ["m-one"]}),
        encoding="utf-8",
    )
    aistudio_env = data_root / "aistudio2api" / ".env"
    aistudio_env.write_text("PROXY_API_KEY=proxy_test_key_1234567890\n", encoding="utf-8")
    aistudio_env.chmod(0o600)

    cpa_yaml = gateway_dir / "cpa.yaml"
    cpa_yaml.write_text(
        f"cpa_conf: {conf}\n"
        f"cpa_auth_dir: {tmp_path / 'auth'}\n"
        f"cpa_declaration: {decl}\n"
        f"cpa_status: {status_file}\n"
        f"cpa_policy: {policy_file}\n"
        f"cpa_specs_dir: ../claude/cpa\n"
        f"docker_data_root: {data_root}\n",
        encoding="utf-8",
    )

    profile_path = profiles_dir / "workstation.yaml"
    profile_path.write_text(
        f'state_dir: "{state_dir}"\n'
        f'cache_dir: "{tmp_path / "cache"}"\n'
        "enabled_modules:\n"
        "  - gateway-cutover\n"
        "plugins:\n"
        "  - name: disabled-cpa\n"
        "    enabled: false\n"
        "    manifest: disabled.yaml\n"
        "    vars: {cpa_settings: disabled.yaml, gateway_settings_dir: disabled}\n"
        "  - name: inactive-cpa\n"
        "    module: disabled-module\n"
        "    manifest: inactive.yaml\n"
        "    vars: {cpa_settings: inactive.yaml, gateway_settings_dir: inactive}\n"
        "  - source: github:example/uniclaudeproxy@main\n"
        "    module: gateway-cutover\n"
        "    vars:\n"
        '      cpa_settings: "../gateway/cpa.yaml"\n'
        '      gateway_settings_dir: "{state_dir}/gateway/settings"\n',
        encoding="utf-8",
    )

    for var in (
        "MPGATEWAY_CPA_SETTINGS",
        "MPCLAUDE_SETTINGS",
        "MPGATEWAY_SETTINGS_DIR",
        "MACTRL_PROFILE",
        "MACCTL_PROFILE",
        "AISTUDIO_ENVFILE",
        "DOCKER_DATA_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)

    read_text = Path.read_text
    profile_reads = []

    def observe_read(path, *args, **kwargs):
        assert path.name not in ("disabled.yaml", "inactive.yaml")
        if path == profile_path:
            profile_reads.append(path)
        return read_text(path, *args, **kwargs)

    for name in ("disabled.yaml", "inactive.yaml"):
        (profiles_dir / name).write_text("schema_version: 1\nname: " + name.removesuffix(".yaml"))
    monkeypatch.setattr(Path, "read_text", observe_read)
    prof = gw_commands.load_service_profile_bundle(profile_path)
    assert prof is not None
    assert list(prof.plugins_vars) == ["uniclaudeproxy"]
    resolved = gw_commands.resolve_cpa_settings(prof)
    assert resolved.cpa_conf == conf
    assert resolved.cpa_specs_dir == specs_dir.resolve()
    assert resolved.docker_data_root == data_root
    assert gw_commands._resolve_gateway_settings_dir(prof) == gw_settings_dir

    # Standalone dispatch reads the profile once and resolves inline vars without an installed plugin.
    profile_reads.clear()
    assert gw_commands.main(["--profile", str(profile_path), "cpa-overrides", "--check"]) == 0
    assert profile_reads == [profile_path]
    capsys.readouterr()

    # Standalone cpa-keys aistudio --status and write resolve spec, conf, and env file from cpa.yaml.
    assert gw_commands.main(["--profile", str(profile_path), "cpa-keys", "aistudio", "--status", "--offline"]) == 0
    out_status = capsys.readouterr().out
    assert "aistudio: unconfigured" in out_status

    assert gw_commands.main(["--profile", str(profile_path), "cpa-keys", "aistudio", "--offline"]) == 0
    assert "proxy_test_key_1234567890" in conf.read_text(encoding="utf-8")
    capsys.readouterr()


def test_pf03_explicit_nonexistent_settings_dir_never_drops_or_falls_back_to_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """PF-03: explicit nonexistent --settings-dir / MPGATEWAY_SETTINGS_DIR / plugin var is preserved and never falls back to cwd."""
    decoy_cwd = tmp_path / "decoy-cwd"
    decoy_cwd.mkdir()
    (decoy_cwd / "claude-code-features.json").write_text('{"client":"claude-code","extracted":{}}\n', encoding="utf-8")
    (decoy_cwd / "agy-features.json").write_text('{"client":"antigravity","extracted":{}}\n', encoding="utf-8")
    monkeypatch.chdir(decoy_cwd)

    for var in ("MACTRL_PROFILE", "MACCTL_PROFILE", "MPGATEWAY_SETTINGS_DIR", "MPGATEWAY_CPA_SETTINGS", "MPCLAUDE_SETTINGS"):
        monkeypatch.delenv(var, raising=False)

    missing = tmp_path / "not-created-yet" / "gateway" / "settings"
    assert not missing.exists()

    # 1. Explicit settings_dir arg, env var, and active plugin var all return the path even before creation.
    assert gw_commands._resolve_gateway_settings_dir(settings_dir=missing) == missing
    assert gw_commands._resolve_gateway_settings_dir(env={"MPGATEWAY_SETTINGS_DIR": str(missing)}) == missing
    prof_with_plugin = type("P", (), {
        "enabled_modules": ["gateway-cutover"],
        "plugins": [{"enabled": True, "module": "gateway-cutover", "vars": {"gateway_settings_dir": str(missing)}}],
    })()
    assert gw_commands._resolve_gateway_settings_dir(prof_with_plugin) == missing

    # 2. --check commands report missing records under the explicit directory (exit 1, not exit 2 "not configured")
    #    and never create the missing directory.
    rc_claude = gw_commands.main(["--settings-dir", str(missing), "claude-features", "--check", "--skip-gate"])
    err_claude = capsys.readouterr().err
    assert rc_claude == 1
    assert "not configured" not in err_claude
    assert str(missing) in err_claude
    assert not missing.exists()

    rc_ctx = gw_commands.main(["--settings-dir", str(missing), "model-context", "--check"])
    err_ctx = capsys.readouterr().err
    assert rc_ctx == 1
    assert "not configured" not in err_ctx
    assert str(missing) in err_ctx
    assert not missing.exists()

    # 3. agy-gate MUST inspect the explicit missing directory and NEVER fall back to Path.cwd().
    rc_gate = gw_commands.main(["--settings-dir", str(missing), "agy-gate", "--json"])
    out_gate = capsys.readouterr().out
    assert rc_gate == 1
    report = json.loads(out_gate)
    assert report["ok"] is False
    assert report["claude_features"] == str(missing / "claude-code-features.json")
    assert report["agy_features"] == str(missing / "agy-features.json")
    assert str(decoy_cwd) not in report["claude_features"]
    assert not missing.exists()

    # 3b. agy-gate with no settings dir configured at all refuses cleanly (rc=2) instead of reading Path.cwd().
    rc_unconf = gw_commands.main(["agy-gate", "--json"])
    err_unconf = capsys.readouterr().err
    assert rc_unconf == 2
    assert "not configured" in err_unconf

    # 4. Non-check sync auto-creates missing explicit settings_dir before invoking the extractor.
    seen_non_check: list[Path] = []
    monkeypatch.setitem(
        gw_commands._SYNCS,
        "codex-features",
        lambda path, **kw: seen_non_check.append(path) or SyncOutcome("ok", True, "ok", exit_code=0),
    )
    assert gw_commands.main(["--settings-dir", str(missing), "codex-features"]) == 0
    assert missing.is_dir()
    assert seen_non_check == [missing / "codex-features.json"]
    capsys.readouterr()



