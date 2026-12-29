"""Test mactrl-docker subcommands, inventory, and standalone images with a fake runner."""

from __future__ import annotations

import io
import json

import pytest

from mpcore.fs import file_lock

from mpcontainers.buildpolicy import BuildRecord, BuildRecordStore
from mpcontainers.cli import main
from mpcontainers.fingerprint import BuildFingerprintResult
from mpcontainers.lifecycle import ContainerManager, Ports, inputs_digest
from mpcontainers.phases import list_inventory
from mpcontainers.runtime import DockerConfigChooser

from test_lifecycle import FP, GATEWAY, HOOK, IMAGE_ID, NOW, FakeDocker, fixed_fingerprint, responder, result


def profile(tmp_path, stacks, images=None):
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir(exist_ok=True)
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    return {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
            "enabled_modules": ["containers"],
            "containers": {"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app"),
                           "stacks": stacks, "images": images or {}}}


def run(tmp_path, prof, argv, fake, **kwargs):
    config = tmp_path / "stacks.json"
    if prof is not None:
        config.write_text(json.dumps(prof))
    out, err = io.StringIO(), io.StringIO()
    ports = Ports(run=fake, environ={"PATH": "/usr/bin:/bin"}, clock=lambda: NOW, sleep=lambda s: None,
                  host=lambda: "host-a", http_status=lambda url, timeout: 200)
    code = main(["--config", str(config), *argv], ports=ports, home=tmp_path / "home", out=out, err=err,
                **kwargs)
    return code, out.getvalue(), err.getvalue()


def test_usage_errors_and_unknown_commands(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, _, err = run(tmp_path, None, [], fake)
    assert code == 2 and "usage: mactrl-docker" in err
    code, _, err = run(tmp_path, None, ["frobnicate"], fake)
    assert code == 2 and "Unknown mactrl-docker command: frobnicate" in err
    for cmd, args in (("unlock", []), ("logs", []), ("bootstrap", ["gateway"])):
        code, _, err = run(tmp_path, prof, [cmd, *args], fake)
        assert code == 2 and err.startswith(f"mactrl-docker {cmd}:")
    disabled = dict(prof, enabled_modules=[])
    code, _, err = run(tmp_path, disabled, ["list"], fake)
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
    for name in ("MACTRL_PROFILE", "MACTRL_CONFIG_DIR"):  # outrank MACCTL_PROFILE; keep the host profile out
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(app, ["update", "docker", "list"], env={"MACCTL_PROFILE": str(machine)})
    assert result.exit_code == 0, result.output
    unknown = CliRunner().invoke(app, ["update", "docker", "frobnicate"], env={"MACCTL_PROFILE": str(machine)})
    assert unknown.exit_code == 2


def test_list_doctor_locks_and_unlock(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, _ = run(tmp_path, prof, ["list"], fake)
    assert code == 0 and "gateway" in out and "enabled" in out and "disabled" in out
    assert run(tmp_path, prof, ["locks"], fake)[1] == "No reservations.\n"
    code, out, _ = run(tmp_path, prof, ["doctor"], fake)
    assert code == 0 and "host_tz:" in out and "data_root:" in out
    code, out, _ = run(tmp_path, prof, ["unlock", "gateway"], fake)
    assert code == 0 and "[ok] unlock:gateway: no reservation" in out


def test_logs_hands_the_terminal_to_compose(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    calls = []
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, _, _ = run(tmp_path, prof, ["logs", "gateway", "--tail", "50"], fake,
                     exec_fn=lambda file, argv, env: calls.append((file, argv, env)))
    assert code == 0
    file, argv, env = calls[0]
    assert file == "docker" and argv[-4:] == ["logs", "--follow", "--tail", "50"]
    assert "--project-name=mactrl-gateway" in argv and env["PLATFORM_DATA_ROOT"].endswith("containers")


def test_deploy_commands_map_to_controller_actions_and_failures_return_one(tmp_path):
    prof = profile(tmp_path, GATEWAY)
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    assert run(tmp_path, prof, ["deploy-status", "gateway"], fake)[0] == 0
    assert run(tmp_path, prof, ["deploy-continue", "gateway"], fake)[0] == 0
    assert run(tmp_path, prof, ["bootstrap", "gateway", "--incumbent", "old-front"], fake)[0] == 0
    assert run(tmp_path, prof, ["bootstrap", "gateway", "--fresh"], fake)[0] == 0
    hooks = fake.matching(lambda a: a[0] == HOOK)
    assert [argv[1] for argv in hooks] == ["status", "continue", "bootstrap", "bootstrap"]
    assert "--incumbent" in hooks[2] and "--fresh" in hooks[3]
    assert run(tmp_path, prof, ["bootstrap", "gateway", "--fresh", "--incumbent", "old-front"], fake)[0] == 2
    code, _, err = run(tmp_path, prof, ["deploy-status", "search-rag"], fake)
    assert code == 1 and "not enabled" in err


def test_mactrl_docker_help_exits_zero_with_zero_side_effects(tmp_path):
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    code, out, err = run(tmp_path, None, ["--help"], fake)
    assert code == 0 and not err and "usage: mactrl-docker" in out
    for cmd, extra in (("bootstrap", ["-h"]), ("down", ["gateway", "--help"]), ("upgrade", ["--help"])):
        code, out, err = run(tmp_path, None, [cmd, *extra], fake)
        assert code == 0 and not err and f"usage: mactrl-docker {cmd}" in out
    assert fake.calls == []


@pytest.mark.parametrize("orb_state, daemon_running, expected_probe", [
    (b"Stopped\n", False, False),
    (b"Starting\n", False, False),
    (b"", False, False),
    (b"Running\n", False, True),
    (b"Running\n", True, True),
])
def test_cleanup_if_running_only_prunes_when_the_daemon_is_ready(
    tmp_path, monkeypatch, orb_state, daemon_running, expected_probe,
):
    def forbidden(self):
        pytest.fail("cleanup must not start Docker or consult registry credential helpers")

    monkeypatch.setattr(ContainerManager, "ensure_daemon", forbidden)
    monkeypatch.setattr(DockerConfigChooser, "select", forbidden)
    base = responder(tmp_path / "state" / "containers")

    def respond(argv):
        if argv == ["orbctl", "status"]:
            return orb_state
        if argv[3:5] == ["info", "--format"] and not daemon_running:
            return result(argv, code=1)
        if argv[3:4] == ["images"]:
            return base(argv) + b"unrelated:stopped\n"
        if "ancestor=unrelated:stopped" in argv and "--all" in argv:
            return b"abc123abc123\n"
        return base(argv)

    fake = FakeDocker(respond)
    code, out, err = run(tmp_path, profile(tmp_path, GATEWAY), ["cleanup", "--light", "--if-running"], fake)
    assert code == 0 and not err
    calls = [argv for argv, _ in fake.calls]
    probes = [["orbctl", "status"]]
    if expected_probe:
        probes.append(["docker", "--context", "orbstack", "info", "--format", "{{.ServerVersion}}"])
    assert calls[:len(probes)] == probes
    if not daemon_running:
        assert out.startswith("[skipped] cleanup:light:")
        assert calls == probes  # No socket traffic while OrbStack is stopped; no mutations in either case.
        return
    assert "[ok] cleanup:light" in out
    assert "[changed] cleanup:images: removed old/thing:1; kept unrelated:stopped (used by a container)" in out
    assert [argv[-1] for argv in fake.matching(lambda argv: argv[3:4] == ["rmi"])] == ["old/thing:1"]
    assert fake.matching(lambda argv: "prune" in argv) == [
        ["docker", "--context", "orbstack", "image", "prune", "--force"],
        ["docker", "--context", "orbstack", "builder", "prune", "--force", "--filter", "until=72h"],
    ]
    assert not fake.matching(lambda argv: argv[0] == "open" or argv[:2] == ["orbctl", "start"])


@pytest.mark.parametrize("busy", ["machine", "deployment", "rollback", None])
def test_cleanup_holds_the_update_and_deployment_locks_or_skips(tmp_path, busy):
    from contextlib import nullcontext

    prof = profile(tmp_path, GATEWAY)
    state = tmp_path / "state"
    update_lock = state / "machine/update.lock"
    deploy_lock = state / "containers/.deploy/gateway/observer.lock"
    base = responder(state / "containers")

    def respond(argv):
        if argv == ["orbctl", "status"]:
            return b"Running\n"
        if "prune" in argv:
            for path in (update_lock, deploy_lock):
                with pytest.raises(BlockingIOError), file_lock(path, blocking=False):
                    pytest.fail(f"cleanup did not hold {path}")
        return base(argv)

    if busy == "rollback":
        deploy_lock.parent.mkdir(parents=True)
        deploy_lock.with_name("rollback.json").write_text("{}")
    locks = {"machine": update_lock, "deployment": deploy_lock}
    fake = FakeDocker(respond)
    with file_lock(locks[busy]) if busy in locks else nullcontext():
        code, out, err = run(tmp_path, prof, ["cleanup", "--light", "--if-running", "--update-lock", str(update_lock)],
                             fake)
    assert code == 0 and not err
    assert len(fake.matching(lambda argv: "prune" in argv)) == (2 if busy is None else 0)
    if busy is not None:
        reasons = {"machine": "machine update in progress", "deployment": "deployment in progress: gateway",
                   "rollback": "deployment rollback retained: gateway"}
        assert out == f"[skipped] cleanup:light: {reasons[busy]}\n"
        assert len(fake.calls) == 2  # Only the two read-only readiness probes.
    for path in (update_lock, deploy_lock):
        with file_lock(path, blocking=False):
            pass  # All locks released on both the success and skip paths.


def test_cleanup_without_if_running_still_errors_when_daemon_is_stopped(tmp_path):
    fake = FakeDocker(lambda argv: result(argv, code=1))
    code, out, err = run(tmp_path, profile(tmp_path, GATEWAY), ["cleanup", "--light"], fake)
    assert code == 1 and out == "" and "Docker daemon is not running." in err
    assert len(fake.calls) == 1 and fake.calls[0][0][3:5] == ["info", "--format"]


def test_upgrade_command_and_disabled_skip(tmp_path, monkeypatch):
    prof = profile(tmp_path, {"aistudio2api": {"enabled": True}})
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    fingerprints = fixed_fingerprint(monkeypatch)
    code, out, _ = run(tmp_path, prof, ["upgrade", "--dry-run"], fake)
    assert code == 0 and "[warning] orbstack-cli: OrbStack is not installed" in out
    assert "[planned] build:aistudio2api" in out and fingerprints == ["aistudio2api"]
    disabled_fake = FakeDocker()
    code, out, err = run(tmp_path, dict(prof, enabled_modules=[]), ["upgrade", "--dry-run"], disabled_fake)
    assert code == 0 and out == "[skipped] containers: disabled\n" and not err
    assert disabled_fake.calls == []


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
    monkeypatch.setattr("mpcontainers.lifecycle.BuildFingerprintPlanner.compute_build",
                        lambda self, name, context, dockerfile: BuildFingerprintResult(
                            stack=name, digest=FP, status="verified", inputs={}, unresolved=[]))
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
