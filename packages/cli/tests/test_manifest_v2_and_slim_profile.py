"""Manifest v2, ABI checking, monorepo transitive wiring, YAML round-trip, ownership/uninstall, and slim profile tests."""

from __future__ import annotations

import json
from pathlib import Path
import re

import pytest
from typer.testing import CliRunner
import yaml

from machine_fakes import FakeRunner, result
from mpcli import brew
from mpcli.main import app, load_managed_services, run_doctor, run_services_phase
from mpcli.manifest import build_adapters, export_profile_env, load_profile
from mpcli.phases import PHASES
from mpcli.plugins import (
    PluginLoadSpec,
    check_manifest_abi,
    expand_env,
    load_ownership_ledger,
    load_plugin_manifest_file,
    plan_phase_order,
    record_plugin_ownership,
    remove_plugin_from_profile,
    resolve_profile_plugins,
    run_external_phase,
    run_fetch_plugins_phase,
    run_plugin_uninstall,
    set_plugin_enabled_in_profile,
)
from mpcli.toolchains import node as node_toolchain
from mpcore.process import ProcessResult

PLATFORM_ROOT = Path(__file__).resolve().parents[3]
REWRITE_ROOT = PLATFORM_ROOT.parent
CONFIG_PRIVATE_ROOT = REWRITE_ROOT / "config-private"

PLUGIN_PATHS: dict[str, Path] = {
    "mactrl-docker": PLATFORM_ROOT / "packages/containers/mactrl-plugin.yaml",
    "uniclaudeproxy": PLATFORM_ROOT / "packages/gateway/mactrl-plugin.yaml",
    "claude-workspace": PLATFORM_ROOT / "packages/workspace/mactrl-plugin.yaml",
    "claude-code-kit": PLATFORM_ROOT / "packages/integrations/claude/mactrl-plugin.yaml",
    "searxng-rag": PLATFORM_ROOT / "packages/integrations/search-rag/mactrl-plugin.yaml",
    "vpnbox": PLATFORM_ROOT / "packages/integrations/vpnbox/mactrl-plugin.yaml",
    "tailscale-lanproxy": PLATFORM_ROOT / "packages/integrations/tailscale-lanproxy/mactrl-plugin.yaml",
    "canvas-lms-mcp": PLATFORM_ROOT / "packages/integrations/canvas/mactrl-plugin.yaml",
    "colab-multi-mcp": PLATFORM_ROOT / "packages/integrations/colab/mactrl-plugin.yaml",
    "rime-context-rerank": PLATFORM_ROOT / "packages/integrations/rime-rerank/mactrl-plugin.yaml",
    "macos-pdf-tools": PLATFORM_ROOT / "packages/integrations/macos-pdf-tools/mactrl-plugin.yaml",
    "mactrl-compute": PLATFORM_ROOT / "packages/compute/mactrl-plugin.yaml",
}


def test_all_checked_in_manifests_are_valid_schema_v2() -> None:
    """Every user-facing plugin ships a valid hand-written schema_version=2 mactrl-plugin.yaml."""
    for expected_name, manifest_path in PLUGIN_PATHS.items():
        assert manifest_path.is_file(), f"Missing checked-in manifest: {manifest_path}"
        data = load_plugin_manifest_file(manifest_path, mactrl_version="0.2.0", core_version="0.2.0")
        assert data["schema_version"] == 2
        assert data["name"] == expected_name
        assert isinstance(data.get("package"), str) and data["package"]
        assert isinstance(data.get("description"), str) and data["description"]
        req = data.get("requires") or {}
        assert req.get("mactrl") == ">=0.2.0,<0.3.0"
        assert req.get("core") == ">=0.2.0,<0.3.0"

    # D-24: tailscale-lanproxy must NOT declare brew_restart_service: [tailscale].
    lanproxy = load_plugin_manifest_file(PLUGIN_PATHS["tailscale-lanproxy"])
    assert "tailscale" not in ((lanproxy.get("requires") or {}).get("brew_restart_service") or [])

    # P-11: colab-multi-mcp declares its uv python_overrides (gemini-web-tui lives standalone outside mactrl).
    colab = load_plugin_manifest_file(PLUGIN_PATHS["colab-multi-mcp"])
    assert "mcp>=2.0.0,<3" in colab["requires"]["python_overrides"]

    # D-39: rime-context-rerank LaunchAgent is Interactive with HOME/LANG/PATH.
    rime = load_plugin_manifest_file(PLUGIN_PATHS["rime-context-rerank"])
    rime_svc = rime["services"][0]
    assert rime_svc["label"] == "org.macos-platform.rime-rerank"
    assert rime_svc["process_type"] == "Interactive"
    assert {"HOME", "LANG", "PATH"} <= set(rime_svc["environment_variables"])

    for plugin, label in (("claude-workspace", "workspace"), ("claude-code-kit", "tmux")):
        manifest = load_plugin_manifest_file(PLUGIN_PATHS[plugin])
        service = next(row for row in manifest["services"] if row["label"] == f"org.macos-platform.{label}")
        assert service["process_type"] == "Interactive"


def test_p01_manifest_v2_abi_version_enforcement(tmp_path: Path) -> None:
    """P-01: requires.mactrl and requires.core PEP 440 specifiers pass when matched and fail fast on mismatch."""
    manifest = tmp_path / "mactrl-plugin.yaml"
    manifest.write_text(
        yaml.safe_dump({
            "schema_version": 2,
            "name": "demo-plugin",
            "requires": {"mactrl": ">=0.2.0,<0.3.0", "core": ">=0.2.0,<0.3.0"},
        }),
        encoding="utf-8",
    )

    loaded = load_plugin_manifest_file(manifest, mactrl_version="0.2.5", core_version="0.2.0")
    assert loaded["name"] == "demo-plugin"

    with pytest.raises(ValueError, match=r"requires mactrl >=0\.2\.0,<0\.3\.0.*installed mactrl is 0\.1\.9"):
        load_plugin_manifest_file(manifest, mactrl_version="0.1.9", core_version="0.2.0")

    with pytest.raises(ValueError, match=r"requires mactrl-core >=0\.2\.0,<0\.3\.0.*installed mactrl-core is 0\.3\.0"):
        load_plugin_manifest_file(manifest, mactrl_version="0.2.0", core_version="0.3.0")

    with pytest.raises(ValueError, match="Invalid PEP 440 specifier"):
        check_manifest_abi({"name": "bad", "requires": {"mactrl": "not-a-spec==="}}, label="bad.yaml")


def test_compute_plugin_owns_its_engines_and_upgrades_them_before_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One module switches every math engine on or off, and its upgrade phase runs after brew and Python."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(PLATFORM_ROOT))
    path = tmp_path / "profile.yaml"
    document = {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"), "enabled_modules": ["compute"],
                "plugins": [{"name": "mactrl-compute", "module": "compute",
                             "source": "github:niuyuanzhao/mactrl@main#packages/compute"}]}
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    resolved = resolve_profile_plugins(load_profile(path, export_env=False))
    assert {"elan-init", "fricas", "juliaup", "minizinc", "octave"} <= set(resolved.requires.brew_formulae)
    assert "sage" in resolved.requires.brew_casks
    assert resolved.services == () or list(resolved.services) == []
    plan = plan_phase_order(PHASES, resolved.phases)
    names = [phase.name for phase in plan.phases]
    assert names.index("brew-upgrade") < names.index("compute-toolchains") < names.index("services")
    assert names.index("python") < names.index("compute-toolchains") and plan.ignored_edges == ()
    path.write_text(yaml.safe_dump({**document, "enabled_modules": []}), encoding="utf-8")
    off = resolve_profile_plugins(load_profile(path, export_env=False))
    assert "octave" not in off.requires.brew_formulae and off.phases in ((), [])


def test_p04_p05_single_plugin_monorepo_auto_wires_transitive_internal_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-04 & P-05: Adding one plugin from the monorepo auto-wires mactrl-core and sibling deps as file:// URLs."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(PLATFORM_ROOT))

    # Case 1: Single simple plugin (canvas-lms-mcp) auto-wires mactrl-core + canvas-lms-mcp via file://.
    p1 = tmp_path / "single-canvas.yaml"
    p1.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": [],
            "plugins": [{"name": "canvas-lms-mcp"}],
        }),
        encoding="utf-8",
    )
    prof1 = load_profile(p1, export_env=False)
    res1 = resolve_profile_plugins(prof1)
    py_reqs1 = res1.requires.python
    assert any(req.startswith(f"canvas-lms-mcp @ file://{PLATFORM_ROOT / 'packages/integrations/canvas'}") for req in py_reqs1)
    assert any(req.startswith(f"mactrl-core @ file://{PLATFORM_ROOT / 'packages/core'}") for req in py_reqs1)

    # Case 2 (P-05): claude-workspace enabled WITHOUT uniclaudeproxy resolves claude-code-kit,
    # mactrl-core[yaml-roundtrip], and all bundle packages from file:// WITHOUT forcing uniclaudeproxy.
    p2 = tmp_path / "workspace-only.yaml"
    p2.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["documents"],
            "plugins": [
                {
                    "name": "claude-workspace",
                    "source": "github:niuyuanzhao/mactrl@main#packages/workspace",
                    "module": "documents",
                }
            ],
        }),
        encoding="utf-8",
    )
    prof2 = load_profile(p2, export_env=False)
    res2 = resolve_profile_plugins(prof2)
    py_map = {req.split(" @ ", 1)[0].split("[", 1)[0]: req for req in res2.requires.python if " @ file://" in req}
    for internal_dist in (
        "claude-workspace",
        "mactrl-core",
        "claude-code-kit",
        "mactrl-documents",
        "mactrl-explainer",
        "mactrl-knowledge",
        "mactrl-notifications",
        "mactrl-transcripts",
        "mactrl-voice",
    ):
        assert internal_dist in py_map, f"Missing transitive internal dep {internal_dist!r} in {res2.requires.python}"
    assert "uniclaudeproxy" not in py_map, "uniclaudeproxy is optional for claude-workspace (P-05)"
    # Missing required sibling plugins produce a doctor diagnostic without crashing load_profile().
    assert res2.missing_plugin_deps == {"claude-workspace": ("claude-code-kit",)}
    doc_res = run_doctor(p2)
    assert any(f["check"] == "plugin:claude-workspace:requires" and not f["ok"] for f in doc_res["findings"])


def test_p10_yaml_roundtrip_preserves_comments_and_anchors_across_plugin_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-10: plugin disable/enable preserves YAML comments and anchors (&anchor / *anchor) via ruamel.yaml."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(PLATFORM_ROOT))

    profile_path = tmp_path / "profile.yaml"
    original = (
        "# Top-level workstation header comment\n"
        f"state_dir: {tmp_path / 'state'}\n"
        f"cache_dir: {tmp_path / 'cache'}\n"
        "enabled_modules:\n"
        "  - integrations\n"
        "# Active plugins block comment\n"
        "plugins:\n"
        "  - name: canvas-lms-mcp\n"
        "    source: github:niuyuanzhao/mactrl@main#packages/integrations/canvas\n"
        "    module: integrations\n"
        "services:\n"
        "  - label: org.example.alpha\n"
        "    program_arguments:\n"
        "      - &shared_bin /usr/bin/true\n"
        "  - label: org.example.beta\n"
        "    program_arguments:\n"
        "      - *shared_bin\n"
    )
    profile_path.write_text(original, encoding="utf-8")

    set_plugin_enabled_in_profile(profile_path, "canvas-lms-mcp", enabled=False)
    after_disable = profile_path.read_text(encoding="utf-8")
    assert "# Top-level workstation header comment" in after_disable
    assert "# Active plugins block comment" in after_disable
    assert "&shared_bin" in after_disable
    assert "*shared_bin" in after_disable
    assert "enabled: false" in after_disable

    set_plugin_enabled_in_profile(profile_path, "canvas-lms-mcp", enabled=True)
    after_enable = profile_path.read_text(encoding="utf-8")
    assert "# Top-level workstation header comment" in after_enable
    assert "# Active plugins block comment" in after_enable
    assert "&shared_bin" in after_enable
    assert "*shared_bin" in after_enable
    assert "enabled: true" in after_enable


def test_d16_d17_d18_d19_d41_s53_plugin_services_mcp_uninstall_and_cache_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-16..D-19, D-41, S-53: services merge+prune, WatchPaths guards, MACTRL_ENABLED_MODULES, MCP JSON, uninstall & cache prune."""
    home = tmp_path / "home"
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(PLATFORM_ROOT))

    state_dir = tmp_path / "state"
    cache_dir = tmp_path / "cache"
    profile_path = tmp_path / "profiles" / "ws.yaml"
    profile_path.parent.mkdir(parents=True)
    profile_path.write_text(
        yaml.safe_dump({
            "state_dir": str(state_dir),
            "cache_dir": str(cache_dir),
            "enabled_modules": ["core", "integrations", "gateway-cutover", "yolonot-keep-approvals"],
            "plugins": [
                {
                    "name": "claude-code-kit",
                    "source": "github:niuyuanzhao/mactrl@main#packages/integrations/claude",
                    "module": "core",
                },
                {
                    "name": "uniclaudeproxy",
                    "source": "github:niuyuanzhao/mactrl@main#packages/gateway",
                    "module": "gateway-cutover",
                },
                {
                    "name": "canvas-lms-mcp",
                    "source": "github:niuyuanzhao/mactrl@main#packages/integrations/canvas",
                    "module": "integrations",
                },
                {
                    "name": "colab-multi-mcp",
                    "source": "github:niuyuanzhao/mactrl@main#packages/integrations/colab",
                    "module": "integrations",
                },
            ],
        }),
        encoding="utf-8",
    )

    loaded = load_profile(profile_path, export_env=False)
    labels = {svc.label for svc in loaded.services}
    assert "org.macos-platform.cpa-overrides" in labels
    assert "org.macos-platform.yolonot-keep-approvals" in labels
    assert "org.macos-platform.colab-keepalive" in labels
    # D-16 / S-53: cpa-overrides is gated on gateway-cutover and yolonot-keep-approvals is opt-in on its own module.
    assert loaded.service_modules["org.macos-platform.cpa-overrides"] == "gateway-cutover"
    assert loaded.service_modules["org.macos-platform.yolonot-keep-approvals"] == "yolonot-keep-approvals"

    # D-17: export_profile_env and expand_env both export MACTRL_ENABLED_MODULES.
    exported = export_profile_env(loaded, target={})
    assert exported["MACTRL_ENABLED_MODULES"] == "core,integrations,gateway-cutover,yolonot-keep-approvals"
    phase_env = expand_env({}, loaded)
    assert phase_env["MACTRL_ENABLED_MODULES"] == "core,integrations,gateway-cutover,yolonot-keep-approvals"

    # D-41 & S-53: without ~/.cli-proxy-api and {state_dir}/containers/gateway, WatchPaths services defer cleanly.
    fake_launchd_calls: list[list[str]] = []

    def fake_runner(argv, *, env=None, capture=True, timeout=None):
        fake_launchd_calls.append(list(argv))
        is_print = argv[1:2] == ["print"]
        return ProcessResult(
            argv=tuple(argv),
            returncode=113 if is_print else 0,
            stdout=b"",
            stderr=b"Could not find service" if is_print else b"",
            timed_out=False,
            duration_ms=1,
        )

    dry_res = run_services_phase(loaded, dry_run=True, runner=fake_runner)
    assert any("org.macos-platform.cpa-overrides" in w for w in dry_res.warnings)
    assert any("org.macos-platform.yolonot-keep-approvals" in w for w in dry_res.warnings)
    assert not any("org.macos-platform.yolonot-keep-approvals" in a for a in dry_res.actions)

    # Once ~/.cli-proxy-api exists WITHOUT cpa-upstream-overrides.json, cpa-overrides STILL defers (P1-08 / S-53).
    (home / ".cli-proxy-api").mkdir()
    (state_dir / "containers" / "gateway").mkdir(parents=True)
    dry_res_partial = run_services_phase(loaded, dry_run=True, runner=fake_runner)
    assert any("org.macos-platform.cpa-overrides" in w for w in dry_res_partial.warnings)
    assert not any("org.macos-platform.cpa-overrides" in a for a in dry_res_partial.actions)
    assert any("org.macos-platform.yolonot-keep-approvals" in a for a in dry_res_partial.actions)

    # Once {state_dir}/cpa/cpa-upstream-overrides.json is seeded too, cpa-overrides becomes eligible.
    decl = state_dir / "cpa" / "cpa-upstream-overrides.json"
    decl.parent.mkdir(parents=True, exist_ok=True)
    decl.write_text('{"overrides": {}}\n', encoding="utf-8")
    dry_res_ready = run_services_phase(loaded, dry_run=True, runner=fake_runner)
    assert any("org.macos-platform.cpa-overrides" in a for a in dry_res_ready.actions)
    assert any("org.macos-platform.yolonot-keep-approvals" in a for a in dry_res_ready.actions)

    # D-18: claude-mcp external phase receives MACTRL_DECLARED_MCP_JSON with enabled plugins' MCP servers.
    fake_mcp_bin = local_bin / "mpclaude-mcp"
    fake_mcp_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_mcp_bin.chmod(0o755)
    captured_env: dict[str, str] = {}

    def capture_phase_runner(argv, *, env=None, capture=True, timeout=None):
        if env:
            captured_env.update(env)
        return result(argv, stdout='{"status":"ok","actions":[]}')

    resolved = resolve_profile_plugins(loaded)
    mcp_phase = next(p for p in resolved.phases if p.name == "claude-mcp")
    run_external_phase(mcp_phase, loaded, dry_run=False, runner=capture_phase_runner)
    declared_path = Path(captured_env["MACTRL_DECLARED_MCP_JSON"])
    declared_before = json.loads(declared_path.read_text(encoding="utf-8"))
    assert set(declared_before) == {"canvas", "colab"}

    # D-19: Record ownership, then disable canvas-lms-mcp via CLI --dry-run and real mode.
    record_plugin_ownership(loaded, resolved)
    ledger = load_ownership_ledger(state_dir)
    assert "canvas-lms-mcp" in ledger["plugins"]
    assert ledger["plugins"]["canvas-lms-mcp"]["mcp_servers"] == ["canvas"]

    fake_canvas_bin = local_bin / "canvas-api"
    fake_canvas_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_canvas_bin.chmod(0o755)

    uninstall_calls: list[list[str]] = []

    def uninstall_runner(argv, *, env=None, capture=True, timeout=None):
        uninstall_calls.append(list(argv))
        return result(argv)

    # Add a fake standalone unreferenced cache checkout to verify cache pruning (D-19).
    stale_cache = cache_dir / "plugins" / "acme__retired-tool"
    stale_cache.mkdir(parents=True)
    fetch_res = run_fetch_plugins_phase(loaded, dry_run=False, runner=uninstall_runner)
    assert not stale_cache.exists()
    assert any("prune unreferenced plugin cache" in a for a in fetch_res.actions)

    # Dry-run disable runs uninstall planning without mutating profile.yaml.
    dry_dis = CliRunner().invoke(
        app,
        ["plugin", "disable", "--profile", str(profile_path), "canvas-lms-mcp", "--dry-run", "--json"],
        obj=uninstall_runner,
    )
    assert dry_dis.exit_code == 0, dry_dis.output
    dry_payload = json.loads(dry_dis.output)
    assert dry_payload["action"] == "would-disable"
    assert any("canvas-api uninstall --dry-run" in a for a in dry_payload["uninstall"]["actions"])

    # Real disable updates profile, runs uninstall step, and removes canvas from MACTRL_DECLARED_MCP_JSON.
    real_dis = CliRunner().invoke(
        app,
        ["plugin", "disable", "--profile", str(profile_path), "canvas-lms-mcp", "--json"],
        obj=uninstall_runner,
    )
    assert real_dis.exit_code == 0, real_dis.output
    assert any(call[:2] == ["canvas-api", "uninstall"] for call in uninstall_calls)

    reloaded = load_profile(profile_path, export_env=False)
    resolved_after = resolve_profile_plugins(reloaded)
    assert set(resolved_after.mcp_servers) == {"colab"}
    run_external_phase(mcp_phase, reloaded, dry_run=False, runner=capture_phase_runner)
    declared_after = json.loads(Path(captured_env["MACTRL_DECLARED_MCP_JSON"]).read_text(encoding="utf-8"))
    assert set(declared_after) == {"colab"}

    # D-19: empty-list npm pruning still reclaims previously plugin-owned npm packages while keeping unmanaged ones.
    npm_prefix = home / ".local" / "share" / "node" / "npm-global"
    for pkg in ("plugin-only-pkg", "user-manual-pkg"):
        d = npm_prefix / "lib" / "node_modules" / pkg
        d.mkdir(parents=True)
        (d / "package.json").write_text(json.dumps({"name": pkg}), encoding="utf-8")
    from mpcli.machine import machine_context

    npm_calls: list[list[str]] = []

    def npm_runner(argv, *, env=None, capture=True, timeout=None):
        npm_calls.append(list(argv))
        return result(argv)

    ctx = machine_context(reloaded, runner=npm_runner, dry_run=False)
    actions: list[str] = []
    warnings: list[str] = []
    node_toolchain.sync_npm_globals(ctx, [], actions, warnings, previously_owned=["plugin-only-pkg"])
    assert "npm uninstall -g plugin-only-pkg" in actions
    assert not any("user-manual-pkg" in a for a in actions)


def test_real_slimmed_workstation_yaml_resolves_all_plugin_services_and_56_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full end-to-end validation of slimmed config-private/profiles/workstation.yaml against checked-in v2 manifests."""
    ws_path = CONFIG_PRIVATE_ROOT / "profiles" / "workstation.yaml"
    if not ws_path.is_file():
        pytest.skip(f"workstation.yaml not present at {ws_path}")

    raw_text = ws_path.read_text(encoding="utf-8")
    raw_doc = yaml.safe_load(raw_text)

    # Extreme slimming invariants: zero -m module paths, zero external_phases, zero external_commands; personal services are the machine's own.
    assert " -m " not in raw_text and ",-m," not in raw_text and "\n      - -m\n" not in raw_text
    assert not raw_doc.get("external_phases")
    assert not raw_doc.get("external_commands")
    raw_service_labels = {s["label"] for s in raw_doc.get("services") or ()}
    assert raw_service_labels >= {"org.macos-platform.tailscaled", "org.macos-platform.sshd"}

    home = tmp_path / "home"
    home.mkdir()
    # Projects that live only on this machine are declared by path: keep them reachable, and count what they declare.
    local_labels = set()
    for entry in raw_doc["plugins"]:
        source = entry.get("source") or ""
        if source.startswith("path:~/"):
            project, link = Path(source[5:]).expanduser(), home / source[7:]
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(project)
            declared = yaml.safe_load((project / "mactrl-plugin.yaml").read_text(encoding="utf-8"))
            local_labels |= {service["label"] for service in declared.get("services") or ()}
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MACTRL_SOURCE_DIR", str(PLATFORM_ROOT))

    profile = load_profile(ws_path, export_env=False)
    resolved = resolve_profile_plugins(profile)

    # 13 plugin-owned LaunchAgents/LaunchDaemons including docker-cleanup and rime-rerank, plus the personal ones the profile names.
    expected_labels = {
        "org.macos-platform.frontdoor-autorecover",
        "org.macos-platform.docker-cleanup",
        "org.macos-platform.cpa-overrides",
        "org.macos-platform.workspace",
        "org.macos-platform.codeserver",
        "org.macos-platform.tmux",
        "org.macos-platform.tmux-keeper",
        "org.macos-platform.session-slim",
        "org.macos-platform.yolonot-keep-approvals",
        "org.macos-platform.vpnbox",
        "org.macos-platform.lanproxy",
        "org.macos-platform.colab-keepalive",
        "org.macos-platform.rime-rerank",
    }
    resolved_labels = {svc.label for svc in profile.services}
    assert resolved_labels == expected_labels | raw_service_labels | local_labels
    workspace = next(svc for svc in profile.services if svc.label == "org.macos-platform.workspace")
    tmux = next(svc for svc in profile.services if svc.label == "org.macos-platform.tmux")
    assert workspace.process_type == tmux.process_type == "Interactive"
    web_apps_flag, = (arg for arg in workspace.program_arguments if arg.startswith("--web-apps-file="))
    assert Path(web_apps_flag.split("=", 1)[1]) == ws_path.parent / ".." / "host" / "web-apps.yaml"
    assert profile.service_modules["org.macos-platform.cpa-overrides"] == "gateway-cutover"
    assert profile.service_modules["org.macos-platform.rime-rerank"] == "rime"

    # All 58 phases resolve in exact W2 DAG order with 0 ignored edges (SM-02 adds ssh-sshd; claude-env adds settings_env; compute adds compute-toolchains).
    plan = plan_phase_order(PHASES, resolved.phases)
    assert plan.ignored_edges == ()
    assert len(plan.phases) == 58

    # vars overrides on claude-md and inkscape remove the need for copied external_phases.
    by_phase = {p.name: p for p in resolved.phases}
    assert "claude-env" in by_phase
    assert "compute-toolchains" in by_phase
    assert "--legacy-block-name" in by_phase["claude-md"].argv
    assert "MacOSConfigs" in by_phase["claude-md"].argv
    assert "--extension-id" in by_phase["inkscape"].argv
    ext_id_idx = by_phase["inkscape"].argv.index("--extension-id")
    assert by_phase["inkscape"].argv[ext_id_idx + 1].endswith(".output.fast_pdf")

    # All 7 MCP servers are owned by their respective enabled plugins.
    assert set(resolved.mcp_servers) == {"canvas", "colab", "ConceptKnowledge", "ConceptExplain", "compute", "webui", "gemini-web"}

    # P-21: platform/examples/profile.yaml has zero unreplaced owner placeholders.
    example_text = (PLATFORM_ROOT / "examples" / "profile.yaml").read_text(encoding="utf-8")
    assert ("<" + "OWNER>") not in example_text
