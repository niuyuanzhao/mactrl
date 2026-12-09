"""The macctl docker subcommands, the inventory groups and standalone images, through the fake runner."""

from __future__ import annotations

import io
import json

from mpcontainers.buildpolicy import BuildRecord, BuildRecordStore
from mpcontainers.commands import macctl_command
from mpcontainers.fingerprint import BuildFingerprintResult
from mpcontainers.lifecycle import ContainerManager, Ports, inputs_digest
from mpcontainers.phases import list_inventory, run_docker_phase

from test_lifecycle import FP, GATEWAY, HOOK, IMAGE_ID, NOW, FakeDocker, responder


def profile(tmp_path, stacks, images=None):
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir(exist_ok=True)
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    return {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["containers"],
            "containers": {"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app"),
                           "stacks": stacks, "images": images or {}}}


def run(tmp_path, prof, name, argv, fake, **kwargs):
    """Call the plug-in exactly as mpcli does: (profile, plug-in name, [subcommand, *args])."""
    out, err = io.StringIO(), io.StringIO()
    ports = Ports(run=fake, environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda s: None,
                  host=lambda: "host-a", http_status=lambda url, timeout: 200)
    code = macctl_command(prof, "docker", [name, *argv], ports=ports, home=tmp_path / "home", out=out, err=err,
                          **kwargs)
    return code, out.getvalue(), err.getvalue()


def test_usage_errors_and_unknown_commands(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    assert run(tmp_path, prof, "frobnicate", [], fake)[0] == 2
    assert run(tmp_path, prof, "unlock", [], fake)[0] == 2
    assert run(tmp_path, prof, "logs", [], fake)[0] == 2
    assert run(tmp_path, prof, "bootstrap", ["gateway"], fake)[0] == 2
    err = io.StringIO()
    assert macctl_command(prof, "docker", [], err=err) == 2 and "A docker command is required" in err.getvalue()
    err = io.StringIO()
    # The subcommand is never taken from the plug-in name slot.
    assert macctl_command(prof, "list", [], err=err) == 2 and "macctl docker" in err.getvalue()
    disabled = dict(prof, enabled_modules=[])
    code, _, err = run(tmp_path, disabled, "list", [], fake)
    assert code == 1 and "not enabled" in err and fake.calls == []


def test_mpcli_external_command_reaches_docktend_list(tmp_path, monkeypatch):
    """`macctl update docker list` reaches `docktend` via profile `external_commands` with zero hardcoded coupling."""
    import os
    from pathlib import Path
    import sys
    from typer.testing import CliRunner

    from mpcli.main import app

    stacks_cfg = tmp_path / "stacks.json"
    stacks_cfg.write_text(json.dumps(profile(tmp_path, GATEWAY)))
    platform_root = Path(__file__).resolve().parents[3]
    py_path = os.pathsep.join([
        str(platform_root / "packages" / "core" / "src"),
        str(platform_root / "packages" / "containers" / "src"),
    ])
    machine = tmp_path / "machine.json"
    machine.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "external_commands": {
            "docker": {
                "argv": [sys.executable, "-m", "mpcontainers.cli", "--config", "{profile_dir}/stacks.json"],
                "env": {"PYTHONPATH": py_path},
            },
        },
    }))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    result = CliRunner().invoke(app, ["update", "docker", "list"], env={"MACCTL_PROFILE": str(machine)})
    assert result.exit_code == 0, result.output
    unknown = CliRunner().invoke(app, ["update", "docker", "frobnicate"], env={"MACCTL_PROFILE": str(machine)})
    assert unknown.exit_code == 2


def test_list_doctor_locks_and_unlock(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, _ = run(tmp_path, prof, "list", [], fake)
    assert code == 0 and "gateway" in out and "enabled" in out and "disabled" in out
    assert run(tmp_path, prof, "locks", [], fake)[1] == "No reservations.\n"
    code, out, _ = run(tmp_path, prof, "doctor", [], fake)
    assert code == 0 and "host_tz:" in out and "data_root:" in out
    code, out, _ = run(tmp_path, prof, "unlock", ["gateway"], fake)
    assert code == 0 and "[ok] unlock:gateway: no reservation" in out


def test_logs_hands_the_terminal_to_compose(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    calls = []
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, _, _ = run(tmp_path, prof, "logs", ["gateway", "--tail", "50"], fake,
                     exec_fn=lambda file, argv, env: calls.append((file, argv, env)))
    assert code == 0
    file, argv, env = calls[0]
    assert file == "docker" and argv[-4:] == ["logs", "--follow", "--tail", "50"]
    assert "--project-name=mactrl-gateway" in argv and env["PLATFORM_DATA_ROOT"].endswith("containers")


def test_deploy_commands_map_to_controller_actions_and_failures_return_one(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    assert run(tmp_path, prof, "deploy-status", ["gateway"], fake)[0] == 0
    assert run(tmp_path, prof, "deploy-continue", ["gateway"], fake)[0] == 0
    assert run(tmp_path, prof, "bootstrap", ["gateway", "--incumbent", "old-front"], fake)[0] == 0
    assert run(tmp_path, prof, "bootstrap", ["gateway", "--fresh"], fake)[0] == 0
    hooks = fake.matching(lambda a: a[0] == HOOK)
    assert [argv[1] for argv in hooks] == ["status", "continue", "bootstrap", "bootstrap"]
    assert "--incumbent" in hooks[2] and "--fresh" in hooks[3]
    assert run(tmp_path, prof, "bootstrap", ["gateway", "--fresh", "--incumbent", "old-front"], fake)[0] == 2
    code, _, err = run(tmp_path, prof, "deploy-status", ["search-rag"], fake)
    assert code == 1 and "not enabled" in err


def test_pf07_migrate_legacy_data_accepts_dry_run_alias(tmp_path):
    """PF-07: `mactrl-docker migrate-legacy-data --dry-run` is accepted as an alias for `--plan`."""
    legacy_root = tmp_path / "legacy-data"
    (legacy_root / "legacy-gw").mkdir(parents=True)
    (legacy_root / "legacy-gw" / "state.txt").write_text("seed\n", encoding="utf-8")
    prof = profile(tmp_path, GATEWAY)
    prof["containers"]["legacy"] = {
        "data_root": str(legacy_root),
        "moves": [{"source": "legacy-gw", "target": "gateway"}],
    }
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code_plan, out_plan, err_plan = run(tmp_path, prof, "migrate-legacy-data", ["--plan"], fake)
    code_dry, out_dry, err_dry = run(tmp_path, prof, "migrate-legacy-data", ["--dry-run"], fake)
    assert code_plan == 0 and code_dry == 0
    assert out_plan == out_dry and "move" in out_dry
    assert err_plan == "" and err_dry == ""
    assert not (tmp_path / "state" / "containers" / "gateway" / "state.txt").exists()


def test_macctl_docker_help_exits_zero_with_zero_side_effects(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    out, err = io.StringIO(), io.StringIO()
    assert macctl_command(prof, "docker", ["--help"], out=out, err=err) == 0
    assert not err.getvalue() and "usage: macctl docker" in out.getvalue()
    for cmd, extra in (("legacy-shutdown", ["--help"]), ("bootstrap", ["-h"]), ("down", ["gateway", "--help"])):
        code, out_text, err_text = run(tmp_path, prof, cmd, extra, fake)
        assert code == 0 and not err_text and f"usage: macctl docker {cmd}" in out_text
    assert fake.calls == []


def test_upgrade_command_and_phase_status(tmp_path):
    prof = profile(tmp_path, {"aistudio2api": {"enabled": True}})
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, _ = run(tmp_path, prof, "upgrade", ["--dry-run"], fake)
    # OrbStack is not installed in the fixture: reported as a warning, like the legacy `|| true` link step.
    assert code == 0 and "[warning] orbstack-cli: OrbStack is not installed" in out
    result = run_docker_phase(dict(prof, enabled_modules=[]), runner=fake)
    assert result.status == "skipped" and result.ok


def test_inventory_reports_selection_pending_deletion_and_missing(tmp_path, monkeypatch):
    prof = profile(tmp_path, {**GATEWAY, "graphiti": {"enabled": True}},
                   images={"vpnbox": {"enabled": True, "context": str(tmp_path / "img"), "tag": "macos-platform-vpnbox",
                                      "owner": "vpnbox"}})
    (tmp_path / "compose" / "graphiti.compose.yaml").unlink()
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    monkeypatch.setattr("mpcontainers.phases.shutil.which", lambda name, path=None: "/usr/local/bin/docker")
    inventory = list_inventory(prof, ports=Ports(run=fake, environ={"PATH": "/usr/bin"}), home=tmp_path / "home")
    assert inventory["selection"] == {"docker/runtime": ["docker-cli"], "docker/stack": ["gateway", "graphiti"],
                                      "docker/image": ["vpnbox"]}
    assert inventory["pending_deletion"]["docker"] == ["retired"]
    assert inventory["missing"] == {"docker/runtime": [], "docker/stack-path": ["graphiti"]}
    monkeypatch.setattr("mpcontainers.phases.shutil.which", lambda name, path=None: None)
    assert list_inventory(prof, ports=Ports(run=fake, environ={"PATH": "/usr/bin"}),
                          home=tmp_path / "home")["missing"]["docker/runtime"] == ["docker-cli"]
    assert list_inventory(dict(prof, enabled_modules=[]))["selection"]["docker/stack"] == []


def test_standalone_image_follows_the_build_policy_with_owner_and_inputs_labels(tmp_path, monkeypatch):
    context = tmp_path / "img"
    context.mkdir()
    for name, body in (("Dockerfile", "FROM alpine:3.22\n"), ("entrypoint.sh", "#!/bin/sh\n"), ("health.sh", "exit 0\n")):
        (context / name).write_text(body)
    images = {"vpnbox": {"enabled": True, "context": str(context), "tag": "macos-platform-vpnbox", "owner": "vpnbox",
                         "input_files": ["Dockerfile", "entrypoint.sh", "health.sh"]}}
    from mpcontainers.settings import profile_view, resolve_profile

    view = profile_view(profile(tmp_path, {}, images))
    resolved = resolve_profile(view, home=tmp_path / "home", environ={}, readlink=lambda p: "/x")
    fake = FakeDocker(responder(resolved.data_root))
    monkeypatch.setattr(ContainerManager, "image_fingerprint", lambda self, image: BuildFingerprintResult(
        stack=image.name, digest=FP, status="verified", inputs={}, unresolved=[]))
    image = resolved.enabled_images[0]
    with ContainerManager(resolved, Ports(run=fake, environ={"PATH": "/usr/bin"}, clock=lambda: NOW)) as manager:
        built = manager.build_image_if_needed(image)
        skipped = manager.build_image_if_needed(image)
    builds = fake.matching(lambda argv: argv[3:4] == ["build"])
    assert built.status == "changed" and skipped.status == "skipped" and len(builds) == 1
    argv = builds[0]
    assert "org.macos-platform.owner=vpnbox" in argv and argv[-1] == str(context)
    assert f"org.macos-platform.inputs={inputs_digest(context, ['Dockerfile', 'entrypoint.sh', 'health.sh'])}" in argv
    record = BuildRecordStore(resolved.build_record_dir).read("image-vpnbox")
    assert record.image_ids == [IMAGE_ID] and record.fingerprint == FP
    BuildRecordStore(resolved.build_record_dir).write(
        "image-vpnbox", BuildRecord(fingerprint=FP, image_ids=[IMAGE_ID], built_at=NOW - 15 * 86400))
    with ContainerManager(resolved, Ports(run=fake, environ={"PATH": "/usr/bin"}, clock=lambda: NOW)) as manager:
        assert manager.build_image_if_needed(image).status == "changed"  # Forced rebuild after 14 days.


def test_sm06_cli_migrate_legacy_data_clone_plan_and_apply(tmp_path):
    legacy = tmp_path / "legacy"
    (legacy / "legacy-gw").mkdir(parents=True)
    (legacy / "legacy-gw" / "state.json").write_text('{"ok": true}\n', encoding="utf-8")
    prof = profile(tmp_path, GATEWAY)
    prof["containers"]["legacy"] = {
        "project_prefix": "legacy-",
        "data_root": str(legacy),
        "moves": [{"source": "legacy-gw", "target": "gateway"}],
    }
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))

    # --clone --plan and --clone --dry-run must both print "clone" and perform zero writes.
    for flag in ("--plan", "--dry-run"):
        code, out, err = run(tmp_path, prof, "migrate-legacy-data", ["--clone", flag], fake)
        assert code == 0, err
        assert out.startswith("clone ") and "source retained" in out
        assert not (tmp_path / "state" / "containers" / "gateway").exists()

    # Applying --clone copies atomically and retains legacy source in place.
    code, out, err = run(tmp_path, prof, "migrate-legacy-data", ["--clone"], fake)
    assert code == 0, err
    assert out.startswith("done ")
    assert (tmp_path / "state" / "containers" / "gateway" / "state.json").read_text(encoding="utf-8") == '{"ok": true}\n'
    assert (legacy / "legacy-gw" / "state.json").read_text(encoding="utf-8") == '{"ok": true}\n'
