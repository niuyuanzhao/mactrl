"""Offline container contracts exercised through injected argv runners."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event

import pytest
import yaml
from pydantic import ValidationError

from mpcore.cache import ObservedSource
from mpcore.fs import DigestMismatchError, file_lock, sha256_hex
from mpcore.process import ProcessResult
from mpcore.reconcile import PlanAction, Reconciler, ResourceItem

from mpcontainers import compose, fingerprint
from mpcontainers.compose import ComposeRunner, OrbStackAdapter, StackAdapter, filter_enabled_stacks
from mpcontainers.fingerprint import BuildFingerprintPlanner
from mpcontainers.specs import BindMountSpec, ContainerObservation, StackSpec


IMAGE = "sha256:" + "1" * 64
OTHER_IMAGE = "sha256:" + "2" * 64
CONTAINER_ID = "a" * 64
DEFAULT_DOCKER = ["docker", "--context", "default"]


def result(argv, stdout=b"", *, code=0, timed_out=False):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=b"",
                         timed_out=timed_out, duration_ms=0)


def row(service="web"):
    return {"ID": CONTAINER_ID[:12], "Service": service, "State": "running", "Health": "healthy"}


def live_record(*, image=IMAGE, state="running", running=True, health="healthy", ident=CONTAINER_ID):
    record = {"id": ident, "image": image, "status": state, "running": running}
    if health is not None:
        record["health"] = health
    return record


def stack_at(path, **kwargs):
    return StackSpec(**({"name": "demo", "compose_file": path / "compose.yaml", "project_name": "demo"} | kwargs))


def desired(stack="demo", *, service="web", image=IMAGE):
    return [ResourceItem(id=stack, desired_state=ContainerObservation(
        stack=stack, running_services=[service], image_digests={service: image}, healthy=True,
    ))]


def test_stack_spec_accepts_defaults_and_overrides(tmp_path):
    path = tmp_path / "compose.yaml"
    spec = StackSpec(name="Demo.1_dev-blue", compose_file=str(path), project_name="demo-1", services=["web.v2"],
                     docker_context="orbstack", env_file=tmp_path / "stack.env",
                     bind_mount_files=[{"target": tmp_path / "settings.json", "file_mode": 0o777}])
    assert spec.compose_file == path
    assert spec.bind_mount_files[0].format == "json"
    assert spec.enabled and not spec.optional and spec.services == ["web.v2"]
    assert StackSpec(name="a" * 64, compose_file=path).name == "a" * 64
    assert stack_at(tmp_path, optional=True, enabled=True).enabled is True
    assert stack_at(tmp_path, optional=True, enabled=None).enabled is False
    assert stack_at(tmp_path, enabled=False).enabled is False
    assert BindMountSpec(target=path, file_mode=0).file_mode == 0
    with pytest.raises(ValidationError):
        stack_at(tmp_path, optional=True, enabled="true")


@pytest.mark.parametrize("name", ["", ".hidden", "../demo", "a/b", "a\\b", "a\n", "not valid", "é", "a" * 65, 42])
def test_stack_spec_rejects_unsafe_slug(tmp_path, name):
    with pytest.raises(ValidationError):
        stack_at(tmp_path, name=name)


@pytest.mark.parametrize("value", ["", "-injected", "has space", "bad\0value", "tab\there", "../escape"])
@pytest.mark.parametrize("field", ["project_name", "services", "docker_context"])
def test_stack_spec_rejects_unsafe_selectors(tmp_path, field, value):
    with pytest.raises(ValidationError):
        stack_at(tmp_path, **{field: ["valid", value] if field == "services" else value})


@pytest.mark.parametrize("field", ["compose_file", "env_file"])
@pytest.mark.parametrize("convert", [str, Path])
def test_stack_spec_rejects_nul_in_config_paths(tmp_path, field, convert):
    with pytest.raises(ValidationError):
        stack_at(tmp_path, **{field: convert("path\0tail")})


@pytest.mark.parametrize("target", ["", "path\0tail", Path("path\0tail")])
def test_bind_mount_rejects_invalid_target(target):
    with pytest.raises(ValidationError):
        BindMountSpec(target=target)


@pytest.mark.parametrize("nested", [False, True])
def test_specs_reject_unknown_fields_without_showing_input(tmp_path, nested):
    with pytest.raises(ValidationError, match="extra_forbidden") as caught:
        if nested:
            stack_at(tmp_path, bind_mount_files=[{"target": tmp_path / "target", "unexpected": "opaque-value"}])
        else:
            stack_at(tmp_path, unexpected="opaque-value")
    assert "opaque-value" not in str(caught.value)


@pytest.mark.parametrize("mode", [True, False, "420", 420.0, -1, 0o1000])
def test_nested_bind_mount_mode_is_strict_and_rejected_before_mutation(tmp_path, mode):
    target = tmp_path / "settings.json"
    target.write_bytes(b"{}")
    before = target.stat()
    with pytest.raises(ValidationError, match="File mode must be an integer"):
        spec = stack_at(tmp_path, bind_mount_files=[{"target": target, "file_mode": mode}])
        ComposeRunner(tmp_path / "locks").publish_bind_mount(spec.bind_mount_files[0], b"null")
    after = target.stat()
    assert (after.st_ino, after.st_mode, target.read_bytes()) == (before.st_ino, before.st_mode, b"{}")
    assert list(tmp_path.iterdir()) == [target]


def test_bind_mount_rejects_mode_assignment_before_publication(tmp_path):
    path = tmp_path / "settings.json"
    spec = BindMountSpec(target=path, file_mode=0o600)
    with pytest.raises(ValidationError):
        spec.file_mode = True
    assert spec.file_mode == 0o600 and not path.exists()


def test_disabled_optional_stack_has_no_effects(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail(f"Unexpected operation: {args}")

    monkeypatch.setattr(compose, "file_lock", forbidden)
    locks = tmp_path / "locks"
    spec = stack_at(tmp_path, docker_context=None, project_name=None, optional=True)
    assert spec.enabled is False
    runner = ComposeRunner(locks, runner=forbidden)
    adapter = StackAdapter([spec], runner)
    assert runner.run_selected([spec], ["down"], release_lock_after_down=True) == {}
    assert adapter.inspect() == []
    assert adapter.verify(desired())
    for op in ("add", "update", "remove"):
        adapter.apply_action(PlanAction(op=op, id=spec.name, reason="test"))
    wanted = [item for stack in filter_enabled_stacks([spec]) for item in desired(stack.name)]
    reconciler = Reconciler()
    assert reconciler.plan(adapter, wanted, allow_prune=True).actions == []
    report = reconciler.apply(adapter, wanted, allow_prune=True)
    assert report.verified and report.applied == [] and report.errors == []
    assert BuildFingerprintPlanner(runner=forbidden).compute(spec).digest is None
    assert not locks.exists()


def test_run_selected_preserves_stack_order_and_pins_effective_project(tmp_path):
    path = tmp_path / "compose file.yaml"
    env = tmp_path / "stack settings.env"
    stacks = [stack_at(tmp_path, name="second", compose_file=path, docker_context="engine", env_file=env),
              stack_at(tmp_path, name="disabled", project_name=None, enabled=False),
              stack_at(tmp_path, name="first", compose_file=path, project_name=None)]
    calls = []

    def fake(argv):
        calls.append(argv)
        return result(argv, b'{"name":"effective"}' if argv[-1] == "json" else b"")

    outputs = ComposeRunner(tmp_path / "locks", runner=fake).run_selected(stacks, ["restart"])
    assert list(outputs) == ["second", "first"]
    assert calls == [
        [*DEFAULT_DOCKER, "compose", "--file", str(path), "config", "--format", "json"],
        ["docker", "--context", "engine", "compose", "--file", str(path), "--project-name=demo",
         "--env-file", str(env), "restart"],
        [*DEFAULT_DOCKER, "compose", "--file", str(path), "--project-name=effective", "restart"],
    ]


@pytest.mark.parametrize("implicit", [False, True])
def test_duplicate_effective_deployment_rejected_before_mutation(tmp_path, implicit):
    a = stack_at(tmp_path)
    b = stack_at(tmp_path, name="different-slug", docker_context="default", project_name=None if implicit else "demo")

    def fake(argv):
        assert implicit and argv[-3:] == ["config", "--format", "json"]
        return result(argv, b'{"name":"demo"}')

    locks = tmp_path / "locks"
    runner = ComposeRunner(locks, runner=fake)
    with pytest.raises(ValueError, match="Duplicate Compose deployment"):
        runner.run_selected([a, b], ["up"])
    with pytest.raises(ValueError, match="Duplicate Compose deployment"):
        StackAdapter([a, b], runner).inspect()
    assert not locks.exists()


def test_same_project_in_different_contexts_has_distinct_guards(tmp_path):
    locks = tmp_path / "locks"
    a = stack_at(tmp_path)
    b = stack_at(tmp_path, name="other-slug", docker_context="engine")
    runner = ComposeRunner(locks, runner=result)
    assert list(runner.run_selected([a, b], ["up"])) == [a.name, b.name]
    assert len(list(locks.glob("*.lock"))) == len(list((locks / ".guards").iterdir())) == 2


@pytest.mark.parametrize("subcommand", [["--project-name=other", "down"], ["down", "--project-name=other"],
                                        ["down", "-p", "other"], ["down", "--context=other"],
                                        ["down", "--host=remote"], ["up", "--profile=optional", "-dpother"]])
def test_compose_suffix_cannot_override_deployment_selectors(tmp_path, subcommand):
    locks = tmp_path / "locks"
    runner = ComposeRunner(locks, runner=lambda argv: pytest.fail(str(argv)))
    with pytest.raises(ValueError):
        runner.run_selected([stack_at(tmp_path)], subcommand)
    assert not locks.exists()


@pytest.mark.parametrize("code,timed_out,cleanup", [(0, False, True), (1, False, True), (None, True, True), (0, False, False)])
def test_down_removes_only_successful_opted_in_marker(tmp_path, code, timed_out, cleanup):
    locks = tmp_path / "locks"
    stack = stack_at(tmp_path)
    calls = []

    def fake(argv):
        assert len(list(locks.glob("*.lock"))) == 1
        calls.append(argv)
        if argv[-1] == "down":
            return result(argv, code=code, timed_out=timed_out)
        assert argv == [*DEFAULT_DOCKER, "ps", "--all", "--quiet", "--filter", "label=com.docker.compose.project=demo"]
        return result(argv)

    runner = ComposeRunner(locks, runner=fake)
    with pytest.raises(ValueError, match="only supported after Compose down"):
        runner.run_selected([stack], ["up"], release_lock_after_down=True)
    assert not locks.exists()
    runner.acquire(stack)
    observed = runner.run_selected([stack], ["down"], release_lock_after_down=cleanup)
    assert observed[stack.name].returncode == code
    removed = cleanup and code == 0 and not timed_out
    assert len(calls) == (2 if removed else 1)
    assert bool(list(locks.glob("*.lock"))) is not removed


def test_same_deployment_guard_covers_down_verification_and_serializes_aliases(tmp_path, monkeypatch):
    locks = tmp_path / "locks"
    stack = stack_at(tmp_path)
    alias = stack_at(tmp_path, name="other-slug", docker_context="default")
    verifying, waiter_at_lock, up_entered, last_at_lock = (Event() for _ in range(4))
    release_verification, release_up, last_entered = Event(), Event(), Event()
    acquired_inodes = []

    @contextmanager
    def instrumented_lock(path):
        if verifying.is_set():
            (last_at_lock if up_entered.is_set() else waiter_at_lock).set()
        with file_lock(path):
            acquired_inodes.append(Path(path).stat().st_ino)
            yield

    monkeypatch.setattr(compose, "file_lock", instrumented_lock)

    def fake(argv):
        if argv[3] == "ps":
            assert len(list(locks.glob("*.lock"))) == 1
            verifying.set()
            assert release_verification.wait(5)
        elif argv[-1] == "up":
            up_entered.set()
            assert release_up.wait(5)
        elif argv[-1] == "restart":
            last_entered.set()
        else:
            assert argv[-1] == "down"
        return result(argv)

    with ThreadPoolExecutor(max_workers=3) as pool:
        try:
            a, b, c = (ComposeRunner(locks, runner=fake) for _ in range(3))
            a.acquire(stack)
            acquired_inodes.clear()
            down = pool.submit(a.run_selected, [stack], ["down"], release_lock_after_down=True)
            assert verifying.wait(5)
            up = pool.submit(b.run_selected, [alias], ["up"])
            assert waiter_at_lock.wait(5) and not up_entered.is_set()
            release_verification.set()
            assert up_entered.wait(5)
            last = pool.submit(c.run_selected, [stack], ["restart"])
            assert last_at_lock.wait(5) and not last_entered.is_set()
        finally:
            release_verification.set()
            release_up.set()
        for pending in (down, up, last):
            pending.result(timeout=5)
    assert len(acquired_inodes) == 3 and len(set(acquired_inodes)) == 1
    assert last_entered.is_set() and len(list(locks.glob("*.lock"))) == 1


def test_bind_mount_publication_keeps_inode_and_rejects_stale_digest(tmp_path):
    path = tmp_path / "settings.json"
    path.write_bytes(b'{"ready":false}')
    inode = path.stat().st_ino
    prior = sha256_hex(path.read_bytes())
    spec = BindMountSpec(target=path, file_mode=0o640)
    runner = ComposeRunner(tmp_path / "locks", runner=lambda argv: pytest.fail(str(argv)))
    new = b'{"ready":true}'
    receipt = runner.publish_bind_mount(spec, new, expected_digest=prior)
    assert receipt.ino == path.stat().st_ino == inode
    assert receipt.digest == sha256_hex(new)
    assert path.stat().st_mode & 0o777 == 0o640
    with pytest.raises(DigestMismatchError):
        runner.publish_bind_mount(spec, b"{}", expected_digest=prior)
    assert path.read_bytes() == new


@pytest.mark.parametrize("format,good,bad", [("json", b"{}", b"{]"), ("json", b"{}", b"NaN"),
                                             ("yaml", b"ready: true", b"ready: [true"), ("text", b"ready", b"\xff")])
def test_invalid_bind_mount_content_leaves_bytes_mode_and_inode_untouched(tmp_path, format, good, bad):
    path = tmp_path / "settings"
    path.write_bytes(good)
    path.chmod(0o600)
    before = path.stat()
    runner = ComposeRunner(tmp_path / "locks")
    spec = BindMountSpec(target=path, format=format, file_mode=0o640)
    with pytest.raises(ValueError, match=f"Invalid {format} bind-mount content"):
        runner.publish_bind_mount(spec, bad, expected_digest=sha256_hex(good))
    assert (path.read_bytes(), path.stat().st_mode, path.stat().st_ino) == (good, before.st_mode, before.st_ino)
    receipt = runner.publish_bind_mount(spec, good)
    assert receipt.ino == before.st_ino and path.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("mode", ["exit", "timeout", "raised_timeout", "spawn", "malformed"])
def test_compose_observation_failure_does_not_plan_start(tmp_path, mode):
    calls = []

    def fake(argv):
        calls.append(argv)
        if mode == "exit":
            return result(argv, code=5)
        if mode == "timeout":
            return result(argv, code=None, timed_out=True)
        if mode == "raised_timeout":
            raise TimeoutExpired(argv, 1)
        if mode == "spawn":
            raise FileNotFoundError(2, "command missing")
        return result(argv, b'{"Service":"web"}\n')

    locks = tmp_path / "locks"
    adapter = StackAdapter([stack_at(tmp_path)], ComposeRunner(locks, runner=fake))
    with pytest.raises(RuntimeError, match="Compose ps"):
        Reconciler().plan(adapter, desired())
    assert len(calls) == 1 and calls[0][-4:] == ["ps", "--format", "json", "--all"]
    assert not locks.exists()


@pytest.mark.parametrize("json_lines", [False, True])
def test_reconciler_apply_verifies_fresh_services_and_immutable_image_ids(tmp_path, json_lines):
    stack = stack_at(tmp_path, services=["web"], docker_context="engine")
    calls = []
    live = {}

    def fake(argv):
        assert argv[:3] == ["docker", "--context", "engine"]
        if argv[3] == "inspect":
            assert argv[4:7] == ["--type", "container", "--format"] and argv[8:] == [CONTAINER_ID[:12]]
            assert all(field in argv[7] for field in (".Id", ".Image", ".State.Status", ".State.Running", ".State.Health"))
            calls.append("inspect")
            return result(argv, json.dumps(live_record(image=live["image"])).encode())
        if argv[3] == "ps":
            assert argv[-1] == "label=com.docker.compose.project=demo"
            calls.append("post-down")
            return result(argv, CONTAINER_ID.encode() if live else b"")
        assert argv[6] == "--project-name=demo"
        op = argv[7]
        calls.append(op)
        if op == "ps":
            records = [row(live["service"])] if live else []
            document = "\n".join(map(json.dumps, records)) if json_lines else json.dumps(records)
            return result(argv, document.encode())
        if op == "up":
            assert argv[8:] == ["-d", "--", "web"]
            live.update(service="web", image=IMAGE)
        else:
            assert op == "down"
            live.clear()
        return result(argv)

    locks = tmp_path / "locks"
    adapter = StackAdapter([stack], ComposeRunner(locks, runner=fake))
    reconciler = Reconciler()
    assert [action.op for action in reconciler.plan(adapter, desired()).actions] == ["add"]
    assert calls == ["ps"] and not locks.exists()
    report = reconciler.apply(adapter, desired())
    assert report.verified and [action.op for action in report.applied] == ["add"]
    assert calls == ["ps", "ps", "up", "ps", "inspect"]
    assert not reconciler.plan(adapter, desired()).has_changes
    live["image"] = OTHER_IMAGE  # Compose ps did not change.
    assert not adapter.verify(desired())
    assert [action.op for action in reconciler.plan(adapter, desired()).actions] == ["update"]
    assert reconciler.apply(adapter, desired()).verified
    live["service"] = "other"
    assert not adapter.verify(desired())
    report = reconciler.apply(adapter, [], allow_prune=True)
    assert report.verified and [action.op for action in report.applied] == ["remove"]
    assert calls[-2:] == ["down", "post-down"] and not live and not list(locks.glob("*.lock"))


@pytest.mark.parametrize("live", [live_record(health=None), live_record(health="unhealthy"),
                                  live_record(state="exited", running=False), live_record(running=False),
                                  live_record(state="paused")])
def test_live_inspect_overrides_stale_compose_health_and_state(tmp_path, live):
    def fake(argv):
        if argv[3] == "inspect":
            assert argv[-1] == CONTAINER_ID[:12]
            return result(argv, json.dumps(live).encode())
        return result(argv, json.dumps([row()]).encode())

    adapter = StackAdapter([stack_at(tmp_path)], ComposeRunner(tmp_path / "locks", runner=fake))
    assert not adapter.inspect()[0].desired_state.healthy
    assert not adapter.verify(desired())


def test_live_inspect_rejects_identity_mismatch(tmp_path):
    def fake(argv):
        records = live_record(ident="b" * 64) if argv[3] == "inspect" else [row()]
        return result(argv, json.dumps(records).encode())

    adapter = StackAdapter([stack_at(tmp_path)], ComposeRunner(tmp_path / "locks", runner=fake))
    with pytest.raises(RuntimeError, match="Invalid live Docker container data"):
        adapter.verify(desired())


@pytest.mark.parametrize("verification", ["remaining", "exit", "timeout"])
def test_prune_preserves_marker_when_post_down_verification_is_not_empty_or_unknown(tmp_path, verification):
    locks = tmp_path / "locks"
    stack = stack_at(tmp_path)

    def fake(argv):
        if argv[3] == "inspect":
            return result(argv, json.dumps(live_record()).encode())
        if argv[3] == "ps":
            assert argv[-1] == "label=com.docker.compose.project=demo"
            assert len(list(locks.glob("*.lock"))) == 1
            if verification == "exit":
                return result(argv, code=1)
            if verification == "timeout":
                raise TimeoutExpired(argv, 1)
            return result(argv, CONTAINER_ID.encode())
        if argv[7] == "ps":
            return result(argv, json.dumps([row()]).encode())
        assert argv[7] == "down"
        return result(argv)

    runner = ComposeRunner(locks, runner=fake)
    runner.acquire(stack)
    adapter = StackAdapter([stack], runner)
    report = Reconciler().apply(adapter, [], allow_prune=True)
    assert not report.verified and report.applied == [] and len(list(locks.glob("*.lock"))) == 1
    error = "left containers" if verification == "remaining" else "Post-down container check"
    assert error in report.errors[0]


def test_reconciler_does_not_infer_convergence_from_successful_up(tmp_path):
    def fake(argv):
        assert argv[7] in ("ps", "up")
        return result(argv, b"[]" if argv[7] == "ps" else b"")

    adapter = StackAdapter([stack_at(tmp_path)], ComposeRunner(tmp_path / "locks", runner=fake))
    report = Reconciler().apply(adapter, desired())
    assert [action.op for action in report.applied] == ["add"]
    assert not report.verified


@pytest.fixture
def build_project(tmp_path):
    # macOS TEMP may be spelled through /var, a system symlink rejected by the descriptor walker.
    tmp_path = tmp_path.resolve(strict=True)
    root = tmp_path / "context"
    root.mkdir()
    # `COPY .` sends the whole context, so every context entry is a build input.
    (root / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")
    (root / "source.txt").write_text("payload\n")
    stack = stack_at(tmp_path)
    document = {"services": {"demo": {"build": {"context": "./context", "dockerfile": "Dockerfile"}}}}

    def fake(argv):
        assert argv == [*DEFAULT_DOCKER, "compose", "--file", str(stack.compose_file), "--project-name=demo", "config"]
        return result(argv, yaml.safe_dump(document).encode())

    return root, stack, document, fake


def test_fingerprint_covers_compose_context_and_dockerfile(build_project):
    root, stack, doc, fake = build_project
    planner = BuildFingerprintPlanner(runner=fake)
    first = planner.compute(stack)
    assert first.status == "verified" and len(first.digest) == 64
    assert first == planner.compute(stack)
    (root / "source.txt").write_text("Payload\n")  # Same size, different bytes.
    changed = planner.compute(stack)
    assert changed.digest != first.digest
    (root / "Dockerfile").write_text("FROM scratch\nCOPY source.txt /\n")
    dockerfile_changed = planner.compute(stack)
    assert dockerfile_changed.digest != changed.digest
    doc["services"]["demo"]["image"] = "example:rebuilt"
    assert planner.compute(stack).digest != dockerfile_changed.digest


@pytest.mark.parametrize("folder", [".git", "__pycache__", "node_modules"])
def test_fingerprint_includes_copied_directories_unless_explicitly_ignored(build_project, folder):
    root, stack, _, fake = build_project
    (root / "Dockerfile").write_text(f"FROM scratch\nCOPY {folder}/ /\n")
    (root / folder).mkdir()
    source = root / folder / "copied"
    source.write_text("old")
    planner = BuildFingerprintPlanner(runner=fake)
    first = planner.compute(stack)
    explicit_ignore = BuildFingerprintPlanner(runner=fake, ignore_dirs=frozenset({folder}))
    before = explicit_ignore.compute(stack)
    source.write_text("new")
    assert first.status == "verified" and planner.compute(stack).digest != first.digest
    assert before.status == "verified" and explicit_ignore.compute(stack) == before


def test_fingerprint_canonicalizes_build_identity_and_ignores_runtime_fields(build_project):
    _, stack, _, _ = build_project
    raw = (b"services:\n  web: {command: [first, second], image: app}\n"
           b"  demo: {build: {context: ./context, args: [A=1, B=2]}, environment: {GEN: one}}\n")
    planner = BuildFingerprintPlanner(runner=lambda argv: result(argv, raw))
    first = planner.compute(stack)
    raw = (b"services:\n  demo: {environment: {GEN: one}, build: {args: [A=1, B=2], context: ./context}}\n"
           b"  web: {image: app, command: [first, second]}\n")
    assert first.status == "verified" and planner.compute(stack) == first
    # Runtime-only changes (other services, environment, generations) never force a rebuild.
    raw = raw.replace(b"first, second", b"second, first").replace(b"GEN: one", b"GEN: two")
    assert planner.compute(stack).digest == first.digest
    # Sequence order inside the build declaration is significant.
    raw = raw.replace(b"A=1, B=2", b"B=2, A=1")
    assert planner.compute(stack).digest != first.digest


@pytest.mark.parametrize("inline", [False, True])
def test_fingerprint_requires_evidence_for_each_mutable_from(build_project, inline):
    root, stack, doc, fake = build_project
    dockerfile = f"FROM app@{IMAGE} AS builder\nfRoM --platform=linux/arm64 \\\n  alpine:latest As stage\nFROM builder\nFROM stage\nFROM scratch\n"
    if inline:
        doc["services"]["demo"]["build"] = {"context": "./context", "dockerfile_inline": dockerfile}
    else:
        (root / "Dockerfile").write_text(dockerfile)
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["base:demo:alpine:latest"]
    seen = []

    def resolve(source_key):
        seen.append(source_key)
        return IMAGE

    resolved = BuildFingerprintPlanner(runner=fake, resolvers={"base:alpine:latest": resolve}).compute(stack)
    assert resolved.status == "verified" and resolved.digest and seen == ["alpine:latest"]


def test_fingerprint_preserves_argument_boundaries_under_custom_escape(build_project):
    root, stack, _, fake = build_project
    (root / "Dockerfile").write_text("# syntax=docker/dockerfile:1\n# escape=`\nFROM`\n  alpine:latest\n")
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["base:demo:alpine:latest"]


def test_fingerprint_checks_each_services_custom_dockerfile(build_project):
    root, stack, doc, fake = build_project
    (root / "custom").mkdir()
    (root / "custom" / "Containerfile").write_text("FROM busybox\n")
    doc["services"]["worker"] = {"build": {"context": "./context", "dockerfile": "custom/Containerfile"}}
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["base:worker:busybox"]


def test_unresolvable_from_is_not_treated_as_a_pin_or_a_forward_alias(build_project):
    root, stack, _, fake = build_project
    (root / "Dockerfile").write_text(f"FROM future\nFROM scratch AS future\nFROM $BASE@{IMAGE}\nFROM bad@sha256:dead\n")
    planner = BuildFingerprintPlanner(runner=fake, resolvers={"base:unrelated": lambda key: IMAGE})
    actual = planner.compute(stack)
    assert actual.status == "unverified_offline" and actual.digest is None
    assert actual.unresolved == [f"base:demo:$BASE@{IMAGE}", "base:demo:bad@sha256:dead", "base:demo:future"]


@pytest.mark.parametrize("kind", ["file", "directory", "root", "ancestor", "internal"])
def test_fingerprint_rejects_context_symlinks(build_project, kind):
    root, stack, doc, fake = build_project
    outside = root.parent / "outside"
    build = doc["services"]["demo"]["build"]
    if kind == "root":
        outside.symlink_to(root, target_is_directory=True)
        build["context"] = "./outside"
    elif kind == "ancestor":
        outside.symlink_to(root.parent, target_is_directory=True)
        build["context"] = "./outside/context"
    elif kind == "directory":
        outside.mkdir()
        (root / "escape").symlink_to(outside, target_is_directory=True)
    elif kind == "internal":
        (root / "internal").symlink_to("source.txt")
    else:
        outside.write_text("outside")
        (root / "escape").symlink_to(outside)
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert computed.status == "error" and computed.digest is None


@pytest.mark.parametrize("directory", [False, True])
def test_fingerprint_open_fails_closed_if_entry_changes_after_stat(build_project, monkeypatch, directory):
    root, stack, _, fake = build_project
    outside = root.parent / "outside"
    victim = root / "swap"
    if directory:
        victim.mkdir()
        outside.mkdir()
        (outside / "payload").write_text("outside")
    else:
        victim.write_text("inside")
        outside.write_text("outside")
    real_open = os.open
    seen = []

    def swapping_open(path, flags, *args, dir_fd=None):
        if path == victim.name and dir_fd is not None:
            assert not seen
            seen.append(flags)
            victim.rename(root.parent / "original")
            victim.symlink_to(outside, target_is_directory=directory)
        return real_open(path, flags, *args, dir_fd=dir_fd)

    monkeypatch.setattr(fingerprint.os, "open", swapping_open)
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert len(seen) == 1 and seen[0] & os.O_NOFOLLOW
    assert bool(seen[0] & os.O_DIRECTORY) is directory
    assert computed.status == "error" and computed.digest is None


def test_fingerprint_does_not_verify_any_unresolved_external_input(build_project):
    _, stack, _, fake = build_project
    calls = []

    def identity(name, value):
        def resolve(source_key):
            assert len(source_key) == 64
            calls.append(name)
            if isinstance(value, Exception):
                raise value
            return value

        return resolve

    planner = BuildFingerprintPlanner(runner=fake, resolvers={
        "dep": identity("dep", IMAGE), "git": identity("git", ConnectionError("offline")),
        "package": identity("package", None),
    })
    for _ in range(2):
        computed = planner.compute(stack)
        assert computed.status == "unverified_offline" and computed.digest is None
        assert computed.unresolved == ["git", "package"]
        assert computed.inputs["resolver:dep"] == IMAGE
    assert calls == ["dep", "git", "package", "git", "package"]


def test_fingerprint_does_not_mark_expired_resolver_evidence_verified(build_project, monkeypatch):
    _, stack, _, fake = build_project
    now = 0.0
    identity = IMAGE

    def observed_source(probe, *, ttl_seconds):
        assert ttl_seconds == 3600.0
        return ObservedSource(probe, ttl_seconds=ttl_seconds, clock=lambda: now)

    monkeypatch.setattr(fingerprint, "ObservedSource", observed_source)
    planner = BuildFingerprintPlanner(runner=fake, resolvers={"dependency": lambda key: identity})
    assert planner.compute(stack).status == "verified"
    identity = None
    now = 3599.0
    assert planner.compute(stack).status == "verified"
    now = 3600.0
    computed = planner.compute(stack)
    assert computed.status == "unverified_offline" and computed.unresolved == ["dependency"]
    assert computed.digest is None and "resolver:dependency" not in computed.inputs


def test_remote_context_without_dockerfile_cannot_verify_even_with_source_identity(build_project):
    _, stack, doc, fake = build_project
    doc["services"]["demo"]["build"]["context"] = "https://example.invalid/source.git#main"
    computed = BuildFingerprintPlanner(runner=fake, resolvers={"context:demo": lambda key: "a" * 40}).compute(stack)
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["dockerfile:demo"]


def test_fingerprint_resolver_cache_isolated_by_stack_and_git_source(build_project):
    _, stack, doc, fake = build_project
    first = "https://example.invalid/repo-one.git#main"
    second = "https://example.invalid/repo-two.git#main"
    build = {"context": first, "dockerfile_inline": "FROM scratch\n"}
    doc["services"]["demo"]["build"] = build
    computed = BuildFingerprintPlanner(runner=fake).compute(stack)
    assert computed.status == "unverified_offline" and computed.unresolved == ["context:demo"]
    seen = []

    def resolve(source):
        seen.append(source)
        return "a" * 40 if source == first else None

    planner = BuildFingerprintPlanner(runner=fake, resolvers={"context:demo": resolve})
    assert planner.compute(stack).status == planner.compute(stack).status == "verified"
    assert planner.compute(stack.model_copy(update={"name": "other"})).status == "verified"
    build["context"] = second
    computed = planner.compute(stack)
    assert seen == [first, first, second]
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["context:demo"]


def test_fingerprint_resolver_cache_isolated_by_resolver_and_base_image(build_project):
    root, stack, doc, fake = build_project
    dockerfile = root / "Dockerfile"
    dockerfile.write_text("FROM alpine:one\n")
    doc["services"]["other"] = {"build": {"context": "./context", "dockerfile_inline": "FROM alpine:one\n"}}
    seen = []

    def other(source):
        seen.append(("other", source))
        return OTHER_IMAGE

    def demo(source):
        seen.append(("demo", source))
        return IMAGE if source == "alpine:one" else None

    planner = BuildFingerprintPlanner(runner=fake, resolvers={"base": demo, "base:other": other})
    assert planner.compute(stack).status == "verified"
    assert planner.compute(stack).status == "verified"
    dockerfile.write_text("FROM alpine:two\n")
    computed = planner.compute(stack)
    assert computed.status == "unverified_offline" and computed.digest is None
    assert computed.unresolved == ["base:demo:alpine:two"]
    assert seen == [("demo", "alpine:one"), ("other", "alpine:one"), ("demo", "alpine:two")]


@pytest.mark.parametrize("app,server,code", [(b"Running", b"", 1), (b"Running", b"29.0.0", 0), (b"Stopped", b"29.0.0", 0)])
@pytest.mark.parametrize("context", [None, "orb-custom"])
def test_orbstack_distinguishes_app_status_and_bound_daemon_readiness(app, server, code, context):
    calls = []

    def fake(argv):
        calls.append(argv)
        if argv[0] == "orbctl":
            return result(argv, app)
        assert argv[:3] == ["docker", "--context", context or "orbstack"]
        return result(argv, server, code=code)

    status = OrbStackAdapter(runner=fake, **({"docker_context": context} if context else {})).probe_status()
    assert status.app_running == (app == b"Running") and status.docker_ready == (code == 0)
    assert not status.status_unknown and len(calls) == 2


@pytest.mark.parametrize("failure", ["timeout", "missing"])
def test_orbstack_status_unknown_never_launches_even_with_fallback(failure):
    calls = []

    def fake(argv):
        calls.append(argv)
        if argv == ["orbctl", "status"]:
            if failure == "timeout":
                raise TimeoutExpired(argv, 1)
            raise FileNotFoundError(2, "No such file or directory", "orbctl")
        assert argv[:4] == ["docker", "--context", "orbstack", "info"]
        return result(argv, code=1)

    status = OrbStackAdapter(runner=fake, allow_cli_fallback=True).ensure_started()
    assert status.status_unknown and not status.app_running and not status.docker_ready
    assert len(calls) == 2


def test_orbstack_starting_waits_for_running_and_cold_nonzero_launches_gui():
    # S-62: Starting is transitional -> waits for Running without bailing out immediately.
    orb_states = iter([b"Starting\n", b"Running\n"])
    docker_ready = iter([(1, b""), (0, b"29.0.0\n")])
    calls = []

    def starting_fake(argv):
        calls.append(list(argv))
        if argv == ["orbctl", "status"]:
            return result(argv, next(orb_states))
        if argv[:4] == ["docker", "--context", "orbstack", "info"]:
            code, out = next(docker_ready)
            return result(argv, out, code=code)
        raise AssertionError(f"Unexpected argv during Starting wait: {argv}")

    status = OrbStackAdapter(
        runner=starting_fake, deadline_seconds=5.0, probe_interval=0.0, allow_cli_fallback=False,
    ).ensure_started()
    assert status.app_running and status.docker_ready and not status.status_unknown
    assert not any(c[:1] == ["open"] for c in calls)

    # S-62: Non-zero / empty cold orbctl status falls through to `open -g -a` instead of bailing out.
    launched = {"opened": False}
    cold_calls = []

    def cold_fake(argv):
        cold_calls.append(list(argv))
        if argv == ["orbctl", "status"]:
            if launched["opened"]:
                return result(argv, b"Running\n")
            return result(argv, b"", code=1)
        if argv[:3] == ["open", "-g", "-a"]:
            launched["opened"] = True
            return result(argv)
        if argv[:4] == ["docker", "--context", "orbstack", "info"]:
            return result(argv, b"29.0.0\n" if launched["opened"] else b"", code=0 if launched["opened"] else 1)
        raise AssertionError(f"Unexpected argv: {argv}")

    cold_status = OrbStackAdapter(
        runner=cold_fake, deadline_seconds=5.0, probe_interval=0.0, allow_cli_fallback=False,
    ).ensure_started()
    assert cold_status.app_running and cold_status.docker_ready and not cold_status.status_unknown
    assert any(c[:3] == ["open", "-g", "-a"] for c in cold_calls)


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, duration):
            assert duration > 0
            self.now += duration

    fake = Clock()
    monkeypatch.setattr(compose, "time", fake)
    return fake


@pytest.mark.parametrize("gui_succeeds,opt_in", [(True, False), (False, False), (False, True)])
def test_orbstack_gui_is_default_and_cli_fallback_requires_opt_in(clock, gui_succeeds, opt_in):
    launch = []
    running = False

    def fake(argv):
        nonlocal running
        if argv == ["orbctl", "status"]:
            return result(argv, b"Running" if running else b"Stopped")
        if argv[0] == "docker":
            return result(argv, b"29.0.0") if running else result(argv, code=1)
        launch.append(argv)
        if argv == ["open", "-g", "-a", "OrbStack"]:
            running = gui_succeeds
            return result(argv, code=0 if running else 1)
        assert argv == ["orbctl", "start"]
        running = True
        return result(argv)

    status = OrbStackAdapter(runner=fake, deadline_seconds=2, probe_interval=0.25,
                             allow_cli_fallback=opt_in).ensure_started()
    assert status.app_running == status.docker_ready == (gui_succeeds or opt_in)
    expected = [["open", "-g", "-a", "OrbStack"]]
    if opt_in:
        expected.append(["orbctl", "start"])
    assert launch == expected and clock.now <= 2


def test_orbstack_one_monotonic_deadline_includes_launch_and_probe_time(clock, monkeypatch):
    calls = []

    def timed_port(argv, *, timeout):
        calls.append((argv[0], timeout))
        elapsed = 0.5 if argv[0] != "open" else 2.5
        clock.now += min(elapsed, timeout)
        if argv == ["orbctl", "status"] and timeout >= elapsed:
            return result(argv, b"Stopped")
        if argv[0] == "open":
            return result(argv)
        return result(argv, code=1)

    monkeypatch.setattr(compose, "_read_argv", timed_port)
    status = OrbStackAdapter(deadline_seconds=4, probe_interval=0.25).ensure_started()
    assert not status.docker_ready and "deadline expired" in status.detail
    assert clock.now == 4
    assert calls == [("orbctl", 4), ("docker", 3.5), ("open", 3), ("orbctl", 0.25)]
