"""Tests for seed_only single-writer file projections (D-23, P-29) and MACTRL_ENABLED_MODULES gating (D-17)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from mpcontainers.cli import load_config_view
from mpcontainers.lifecycle import ContainerManager, Ports
from mpcontainers.projection import project_file, project_stack_files
from mpcontainers.settings import module_enabled, resolve_profile
from mpcontainers.specs import FileProjection, FileProjectionSpec

from test_lifecycle import NOW, FakeDocker

PLATFORM_ROOT = Path(__file__).resolve().parents[3]
CONFIG_PRIVATE_ROOT = PLATFORM_ROOT.parent / "config-private"


def test_d23_p29_seed_only_projection_seeds_once_and_preserves_control_panel_edits(tmp_path: Path) -> None:
    """D-23 / P-29: seed_only=True seeds a missing file once and NEVER overwrites subsequent runtime edits."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    data_root = tmp_path / "data"
    data_root.mkdir()

    src_policy = cfg_dir / "search-rag-policy.json"
    initial_payload = json.dumps({"max_results": 8, "rerank": True}) + "\n"
    src_policy.write_text(initial_payload, encoding="utf-8")

    spec = FileProjectionSpec(
        source=str(src_policy),
        target_rel="projected/search-rag/search-rag-policy.json",
        seed_only=True,
    )

    # First run seeds the missing file.
    first = project_file(spec, data_root, config_dir=cfg_dir)
    assert first == "written"
    target = data_root / spec.target_rel
    assert target.read_text(encoding="utf-8") == initial_payload

    # Simulate Control Panel editing the runtime policy file in place.
    edited_payload = json.dumps({"max_results": 20, "rerank": False, "edited_by": "control-panel"}) + "\n"
    target.write_text(edited_payload, encoding="utf-8")
    inode_before = os.stat(target).st_ino

    # Subsequent project_file and project_stack_files calls MUST NOT overwrite the Control Panel edit.
    second = project_file(spec, data_root, config_dir=cfg_dir)
    assert second == "seeded_exists"
    assert target.read_text(encoding="utf-8") == edited_payload
    assert os.stat(target).st_ino == inode_before

    batch = project_stack_files([spec], data_root, config_dir=cfg_dir)
    assert batch == {spec.target_rel: "seeded_exists"}
    assert target.read_text(encoding="utf-8") == edited_payload


def test_d23_normal_projection_still_updates_and_preserves_inode(tmp_path: Path) -> None:
    """Non-seed_only projections (searxng-settings.yml, trusted-remote.json) still sync updates in place."""
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    data_root = tmp_path / "data"
    data_root.mkdir()

    src = cfg_dir / "trusted-remote.json"
    src.write_text('{"hosts": ["a"]}\n', encoding="utf-8")
    spec = FileProjection(source=str(src), target_rel="projected/gateway/trusted-remote.json", seed_only=False)

    assert project_file(spec, data_root, config_dir=cfg_dir) == "written"
    target = data_root / spec.target_rel
    inode = os.stat(target).st_ino

    src.write_text('{"hosts": ["a", "b"]}\n', encoding="utf-8")
    assert project_file(spec, data_root, config_dir=cfg_dir) == "written"
    assert target.read_text(encoding="utf-8") == '{"hosts": ["a", "b"]}\n'
    assert os.stat(target).st_ino == inode


def test_d17_load_config_view_honors_mactrl_enabled_modules_without_stacks_yaml_duplication(tmp_path: Path) -> None:
    """D-17: stacks.yaml omits enabled_modules; MACTRL_ENABLED_MODULES gates gateway-cutover stacks dynamically."""
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n", encoding="utf-8")

    stacks_yaml = tmp_path / "stacks.yaml"
    stacks_yaml.write_text(
        yaml.safe_dump({
            "state_dir": str(tmp_path / "state"),
            "cache_dir": str(tmp_path / "cache"),
            "compose_dir": str(compose_dir),
            "stacks": {
                "bifrost": {"enabled": True, "module": "gateway-cutover"},
                "gateway": {"enabled": True, "module": "gateway-cutover"},
                "search-rag": {"enabled": True, "module": "gateway-cutover"},
                "aistudio2api": {"enabled": True, "module": "gateway-cutover"},
                "graphiti": {"enabled": True, "module": "gateway-cutover"},
            },
        }),
        encoding="utf-8",
    )

    # Disabling gateway-cutover via MACTRL_ENABLED_MODULES disables all 5 gateway-cutover stacks.
    view_off = load_config_view(stacks_yaml, environ={"MACTRL_ENABLED_MODULES": "core,containers"})
    assert module_enabled(view_off) is True
    resolved_off = resolve_profile(view_off, home=tmp_path / "home")
    assert resolved_off.enabled_stacks == ()

    # Enabling gateway-cutover enables all 5 stacks.
    view_on = load_config_view(stacks_yaml, environ={"MACTRL_ENABLED_MODULES": "core,containers,gateway-cutover"})
    resolved_on = resolve_profile(view_on, home=tmp_path / "home")
    assert {s.name for s in resolved_on.enabled_stacks} == {"bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"}

    # Disabling containers itself disables the container module completely.
    view_no_containers = load_config_view(stacks_yaml, environ={"MACTRL_ENABLED_MODULES": "core"})
    assert module_enabled(view_no_containers) is False

    # Omitting MACTRL_ENABLED_MODULES falls back to declared stack modules for direct standalone CLI usage.
    view_default = load_config_view(stacks_yaml, environ={})
    assert module_enabled(view_default) is True
    resolved_default = resolve_profile(view_default, home=tmp_path / "home")
    assert {s.name for s in resolved_default.enabled_stacks} == {"bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"}


def test_real_slimmed_stacks_yaml_contract(tmp_path: Path) -> None:
    """Real config-private/containers/stacks.yaml omits enabled_modules/MACTRL_CORE_SPEC/cache contexts and marks search-rag-policy seed_only."""
    stacks_yaml = CONFIG_PRIVATE_ROOT / "containers" / "stacks.yaml"
    if not stacks_yaml.is_file():
        pytest.skip(f"stacks.yaml not present at {stacks_yaml}")

    raw_doc = yaml.safe_load(stacks_yaml.read_text(encoding="utf-8"))
    assert "enabled_modules" not in raw_doc
    assert "MACTRL_CORE_SPEC" not in (raw_doc.get("env") or {})
    raw_text = stacks_yaml.read_text(encoding="utf-8")
    assert "GATEWAY_BUILD_CONTEXT" not in raw_text
    assert "FRONTDOOR_BUILD_CONTEXT" not in raw_text
    assert "SEARCH_RAG_BUILD_CONTEXT" not in raw_text
    assert "niuyuanzhao__" not in raw_text

    # Preserves S-61 Bifrost snapshots backup path.
    assert raw_doc["stacks"]["bifrost"]["env"]["BIFROST_SNAPSHOTS_DIR"] == "{home}/Documents/DockerData/snapshots"

    # search-rag-policy.json is seed_only=True; gateway projects trusted-remote.json and pricing-aliases.json.
    view = load_config_view(stacks_yaml, environ={"MACTRL_ENABLED_MODULES": "containers,gateway-cutover"})
    resolved = resolve_profile(view, home=tmp_path / "home")
    rag_stack = resolved.stack("search-rag")
    policy_proj = next(p for p in rag_stack.file_projections if p.target_rel.endswith("search-rag-policy.json"))
    assert policy_proj.seed_only is True

    gw_stack = resolved.stack("gateway")
    gw_targets = {p.target_rel for p in gw_stack.file_projections}
    assert "projected/gateway/trusted-remote.json" in gw_targets
    assert "projected/gateway/pricing-aliases.json" in gw_targets

    # Verify ContainerManager.project_files preserves Control Panel edits on search-rag-policy.json.
    ports = Ports(run=FakeDocker(), environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda _: None)
    with ContainerManager(resolved, ports, dry_run=False) as mgr:
        step1 = mgr.project_files("search-rag")
        assert step1.status == "changed"
        live_policy = resolved.data_root / "projected/search-rag/search-rag-policy.json"
        live_policy.write_text('{"custom_edit": true}\n', encoding="utf-8")
        step2 = mgr.project_files("search-rag")
        assert step2.status == "ok"
        assert "seeded_exists" in step2.detail
        assert live_policy.read_text(encoding="utf-8") == '{"custom_edit": true}\n'


def test_p0_08_gateway_fresh_mac_seeds_all_create_host_path_false_mounts_without_overwriting(tmp_path: Path) -> None:
    """P0-08 (D-03): pre-flight seeds every create_host_path: false gateway mount on a fresh Mac and preserves existing user files."""
    import stat

    from mpcontainers.catalog import default_compose_dir
    from mpcontainers.settings import ProfileView

    compose_dir = default_compose_dir()
    gw_compose = yaml.safe_load((compose_dir / "gateway.compose.yaml").read_text(encoding="utf-8"))
    no_create_mounts = [
        v for v in gw_compose["services"]["gateway"]["volumes"]
        if isinstance(v, dict) and (v.get("bind") or {}).get("create_host_path") is False
    ]
    assert len(no_create_mounts) == 14

    home = tmp_path / "home"
    home.mkdir()
    settings_dir = tmp_path / "state" / "gateway" / "settings"
    cpa_logs = home / ".cli-proxy-api" / "logs"
    projected_pricing = tmp_path / "state" / "containers" / "projected" / "gateway" / "pricing-aliases.json"
    projected_trusted = tmp_path / "state" / "containers" / "projected" / "gateway" / "trusted-remote.json"

    # Pre-create one existing user file (routes.yaml) to prove seed-only never overwrites it.
    settings_dir.mkdir(parents=True)
    custom_routes = "version: 1\nroutes:\n  custom:\n    candidates: []\n"
    (settings_dir / "routes.yaml").write_text(custom_routes, encoding="utf-8")

    view = ProfileView(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        enabled_modules=["containers"],
        containers={
            "compose_dir": str(compose_dir),
            "orbstack_app": str(tmp_path / "OrbStack.app"),
            "stacks": {
                "gateway": {
                    "enabled": True,
                    "deploy_hook": ["/opt/test/ucp-release"],
                    "env": {
                        "GATEWAY_SETTINGS_DIR": str(settings_dir),
                        "GATEWAY_PRICING_ALIASES_FILE": str(projected_pricing),
                        "GATEWAY_TRUSTED_REMOTE_FILE": str(projected_trusted),
                    },
                }
            },
        },
    )
    resolved = resolve_profile(view, home=home, environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")

    def fake_respond(argv):
        if "compose" in argv and "config" in argv and "json" in argv:
            return json.dumps({
                "name": "mactrl-gateway",
                "services": {"gateway": {"volumes": [{"type": "bind", "source": str(resolved.data_root / "gateway"), "target": "/data"}]}},
            }).encode()
        if argv[3:5] == ["info", "--format"]:
            return b"29.0.0\n"
        return None

    ports = Ports(run=FakeDocker(fake_respond), environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda _: None)
    with ContainerManager(resolved, ports, dry_run=False) as mgr:
        mgr.sync_stacks(["gateway"])

    # Resolve every create_host_path: false mount source from gateway.compose.yaml and assert it exists on disk!
    def _resolve_mount_source(raw: str) -> Path:
        if raw.startswith("${CPA_LOGS_DIR"):
            return cpa_logs
        if raw.startswith("${GATEWAY_PRICING_ALIASES_FILE"):
            return projected_pricing
        if raw.startswith("${GATEWAY_TRUSTED_REMOTE_FILE"):
            return projected_trusted
        filename = raw.rsplit("/", 1)[-1]
        return settings_dir / filename

    for mount in no_create_mounts:
        host_path = _resolve_mount_source(mount["source"])
        assert host_path.exists(), f"Missing fresh-Mac create_host_path:false mount: {host_path}"
        if host_path == cpa_logs:
            assert host_path.is_dir()
        else:
            assert host_path.is_file()
            if host_path.name == "routes.yaml":
                assert host_path.read_text(encoding="utf-8") == custom_routes
            else:
                assert stat.S_IMODE(host_path.stat().st_mode) == 0o644
                assert json.loads(host_path.read_text(encoding="utf-8")) == {}


def test_p1_23_d40_optional_gateway_decision_secret_projections(tmp_path: Path) -> None:
    """P1-23 (D-40): optional allow_missing=True decision key projections don't fail on fresh Macs and project when present."""
    from mpcore.credentials import CredentialBroker

    stacks_yaml = CONFIG_PRIVATE_ROOT / "containers" / "stacks.yaml"
    if not stacks_yaml.is_file():
        pytest.skip(f"stacks.yaml not present at {stacks_yaml}")

    home = tmp_path / "home"
    home.mkdir()
    view = load_config_view(stacks_yaml, environ={"MACTRL_ENABLED_MODULES": "containers,gateway-cutover"})
    resolved = resolve_profile(view, home=home)
    gw = resolved.stack("gateway")
    by_filename = {p.filename: p for p in gw.secret_projections}
    assert "aistudio-decision.key" in by_filename and by_filename["aistudio-decision.key"].allow_missing is True
    assert "decision-api.vk" in by_filename and by_filename["decision-api.vk"].allow_missing is True

    # Seed only the required postgres-password; omit optional decision keys.
    pg_pw = Path(by_filename["postgres.env"].secret.location)
    pg_pw.parent.mkdir(parents=True, exist_ok=True)
    pg_pw.write_text("pg-secret-value\n", encoding="utf-8")
    os.chmod(pg_pw, 0o600)

    ports = Ports(run=FakeDocker(), broker=CredentialBroker(env={}), environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda _: None)
    with ContainerManager(resolved, ports) as mgr:
        # Strict allow_missing=False still succeeds cleanly because optional decision keys carry allow_missing=True.
        step = mgr.project_secrets("gateway", allow_missing=False)
        assert step.status == "changed"
        assert "aistudio-decision-key=missing" in step.detail
        assert "decision-api-vk=missing" in step.detail

        # When decision keys exist on the host, they project cleanly into {data_root}/gateway/.
        aistudio_src = Path(by_filename["aistudio-decision.key"].secret.location)
        aistudio_src.write_text("decision-key-xyz", encoding="utf-8")
        os.chmod(aistudio_src, 0o600)
        vk_src = Path(by_filename["decision-api.vk"].secret.location)
        vk_src.write_text("vk-secret-123", encoding="utf-8")
        os.chmod(vk_src, 0o600)

        step2 = mgr.project_secrets("gateway", allow_missing=False)
        assert step2.status == "changed"
        assert (resolved.data_root / "gateway" / "aistudio-decision.key").read_text(encoding="utf-8") == "decision-key-xyz"
        assert (resolved.data_root / "gateway" / "decision-api.vk").read_text(encoding="utf-8") == "vk-secret-123"

