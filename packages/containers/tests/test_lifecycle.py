"""Update-path decisions of the container manager, exercised through a fake process runner."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest

from mpcore.credentials import CredentialBroker, SecretRef
from mpcore.process import ProcessResult

from mpcontainers import lifecycle
from mpcontainers.buildpolicy import BuildRecord, BuildRecordStore, decide_build
from mpcontainers.compose import ComposeRunner, HostLockError
from mpcontainers.fingerprint import BuildFingerprintResult
from mpcontainers.lifecycle import ContainerManager, ContainersError, Ports
from mpcontainers.phases import run_docker_phase
from mpcontainers.projection import ProjectionError, project_secret
from mpcontainers.runtime import DockerConfigChooser
from mpcontainers.settings import ProfileView, detect_host_tz, resolve_profile
from mpcontainers.specs import SecretProjection

NOW = 2_000_000_000.0
DAY = 86400
FP = "a" * 64
OTHER_FP = "b" * 64
IMAGE_ID = "sha256:" + "c" * 64
HOOK = "/opt/test/gateway-release"


def result(argv, stdout=b"", *, code=0, stderr=b""):
    return ProcessResult(argv=list(argv), returncode=code, stdout=stdout, stderr=stderr, timed_out=False,
                         duration_ms=0)


class FakeDocker:
    """Records every argv with its keyword arguments and answers through a per-test responder."""

    def __init__(self, respond=None):
        self.calls: list[tuple[list[str], dict]] = []
        self.respond = respond or (lambda argv: None)

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append((argv, kwargs))
        if argv[-1:] == ["get"] and argv[0].endswith(("docker-credential-osxkeychain", "docker-credential-desktop")):
            return result(argv, code=1)
        answer = self.respond(argv)
        if answer is None:
            return result(argv)
        return answer if isinstance(answer, ProcessResult) else result(argv, answer)

    def index(self, predicate) -> int:
        for position, (argv, _) in enumerate(self.calls):
            if predicate(argv):
                return position
        raise AssertionError("no matching call")

    def matching(self, predicate) -> list[list[str]]:
        return [argv for argv, _ in self.calls if predicate(argv)]


def model_for(stack: str, data_root: Path) -> bytes:
    services = {
        "gateway": {"gateway": {"build": {"context": "."}, "image": "mactrl/gateway:local",
                                "volumes": [{"type": "bind", "source": str(data_root / "gateway"), "target": "/data"}]},
                    "frontdoor": {"build": {"context": "."}, "image": "mactrl/frontdoor:local"}},
        "search-rag": {"searxng": {"image": "searxng/searxng:latest"},
                       "searxng-bridge": {"build": {"context": "."}, "image": "mactrl/search-rag:local",
                                          "volumes": [{"type": "bind", "source": str(data_root / "search-rag/cache"),
                                                       "target": "/data/cache"},
                                                      {"type": "bind", "source": "/etc/hosts", "target": "/x"}]}},
        "aistudio2api": {"aistudio2api": {"image": "ghcr.io/example/aistudio2api:latest"},
                        "gemini-web2api": {"build": {"context": "../images/gemini-web2api"},
                                          "image": "mactrl/gemini-web2api:local"}},
    }[stack]
    return json.dumps({"name": f"mactrl-{stack}", "services": services}).encode()


def is_compose(argv, *words):
    return "compose" in argv and all(word in argv for word in words)


def stack_of(argv):
    for item in argv:
        if item.startswith("--project-name=mactrl-"):
            return item.split("mactrl-", 1)[1]
    return None


def make_manager(tmp_path, respond, stacks, *, dry_run=False, http_status=lambda url, timeout: 200,
                 broker=None, host="host-a"):
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir(exist_ok=True)
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    view = ProfileView(state_dir=str(tmp_path / "state"), cache_dir=str(tmp_path / "cache"),
                       enabled_modules=["containers"],
                       containers={"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app"),
                                   "stacks": stacks, "env": {"SHARED": "1"}})
    resolved = resolve_profile(view, home=tmp_path / "home", environ={"PATH": "/usr/bin:/bin"},
                               readlink=lambda path: "/var/db/timezone/zoneinfo/America/Chicago")
    fake = FakeDocker(respond)
    ports = Ports(run=fake, http_status=http_status, clock=lambda: NOW, sleep=lambda seconds: None,
                  host=lambda: host, broker=broker or CredentialBroker(env={}), environ={"PATH": "/usr/bin:/bin"},
                  http_client=lambda: httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(503))))
    return ContainerManager(resolved, ports, dry_run=dry_run), fake


def responder(data_root: Path, *, running=("gateway",), deployed=("gateway",), images=True, health_projects=()):
    def respond(argv):
        if is_compose(argv, "config", "json"):
            return model_for(stack_of(argv), data_root)
        if argv[3:5] == ["info", "--format"]:
            return b"29.0.0\n"
        if is_compose(argv, "ps", "--services"):
            return b"svc\n" if stack_of(argv) in running else b""
        if argv[3:4] == ["ps"] and any(a.startswith("label=com.docker.compose.project=mactrl-") for a in argv):
            project = next(a for a in argv if a.startswith("label=com.docker.compose.project=")).split("mactrl-", 1)[1]
            return b"abc123abc123\n" if project in deployed else b""
        if argv[3:4] == ["ps"] and "--format" in argv:
            return b"mactrl-gateway\nmactrl-retired\nunrelated\n"
        if argv[3:5] == ["image", "inspect"]:
            if "--format" in argv and argv[argv.index("--format") + 1] == "{{.Id}}":
                return IMAGE_ID.encode() if images else result(argv, code=1)
            return b"null\n"
        if argv[3:4] == ["images"]:
            return b"mactrl/gateway:local\nold/thing:1\n"
        return None

    return respond


def fixed_fingerprint(monkeypatch, digest=FP, **extra):
    calls = []

    def fingerprint(self, stack):
        calls.append(stack.name)
        return BuildFingerprintResult(stack=stack.name, digest=digest, status="verified" if digest else "unverified_offline",
                                      inputs={}, unresolved=[] if digest else ["base:x"], **extra)

    monkeypatch.setattr(ContainerManager, "fingerprint", fingerprint)
    return calls


GATEWAY = {"gateway": {"enabled": True, "deploy_hook": [HOOK]}}


# ----- build policy -----------------------------------------------------------------------------

def test_decide_build_orders_age_gate_and_image_presence_before_the_fingerprint():
    record = BuildRecord(fingerprint=FP, image_ids=[IMAGE_ID], built_at=NOW - 13 * DAY)
    probes = []

    def fingerprint():
        probes.append(1)
        return FP

    assert decide_build(record, now=NOW, max_age_days=14, images_present=lambda ids: True,
                        fingerprint=fingerprint).build is False
    old = record.model_copy(update={"built_at": NOW - 14 * DAY})
    decision = decide_build(old, now=NOW, max_age_days=14, images_present=lambda ids: True, fingerprint=fingerprint)
    assert decision.build and "14 days" in decision.reason and len(probes) == 1
    missing = decide_build(record, now=NOW, max_age_days=14, images_present=lambda ids: False, fingerprint=fingerprint)
    assert missing.build and len(probes) == 1
    unknown = decide_build(record, now=NOW, max_age_days=14, images_present=lambda ids: True, fingerprint=lambda: None)
    assert not unknown.build and unknown.fingerprint_unverified
    assert decide_build(record, now=NOW, max_age_days=14, images_present=lambda ids: True,
                        fingerprint=lambda: OTHER_FP).build
    assert decide_build(None, now=NOW, max_age_days=14, images_present=lambda ids: True, fingerprint=lambda: FP).build


@pytest.mark.parametrize("age_days,images,current,builds", [
    (1, True, FP, False),         # fingerprint unchanged: skip
    (14, True, FP, True),         # forced rebuild after 14 days even with identical inputs
    (1, False, FP, True),         # recorded image removed
    (1, True, OTHER_FP, True),    # inputs changed
    (1, True, None, False),       # fingerprint unavailable: keep previous decision
])
def test_build_if_needed_skips_or_rebuilds(tmp_path, monkeypatch, age_days, images, current, builds):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root, images=images)
    BuildRecordStore(manager.resolved.build_record_dir).write(
        "search-rag", BuildRecord(fingerprint=FP, image_ids=[IMAGE_ID], built_at=NOW - age_days * DAY))
    fixed_fingerprint(monkeypatch, digest=current)
    stack = manager.resolved.stack("search-rag")
    with manager:
        step = manager.build_if_needed(stack)
    built = fake.matching(lambda argv: is_compose(argv, "build"))
    assert bool(built) is builds
    if builds:
        assert built[0][-1] == "--pull" and step.status == "changed"
        record = BuildRecordStore(manager.resolved.build_record_dir).read("search-rag")
        if images:
            assert record.built_at == NOW and record.image_ids == [IMAGE_ID] and record.fingerprint == current
        else:  # The built image cannot be observed, so the old record must not be refreshed.
            assert record.built_at == NOW - age_days * DAY and "not found" in step.detail
    else:
        assert step.status == ("warning" if current is None else "skipped")


def test_aistudio2api_builds_the_local_bridge_before_pulling_the_rolling_image(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"aistudio2api": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    fixed_fingerprint(monkeypatch)
    stack = manager.resolved.stack("aistudio2api")
    with manager:
        steps = manager.prepare_images(stack)
    assert [step.status for step in steps] == ["changed", "ok"]
    builds = fake.matching(lambda argv: is_compose(argv, "build"))
    pulls = fake.matching(lambda argv: is_compose(argv, "pull"))
    assert len(builds) == len(pulls) == 1
    assert builds[0][-2:] == ["build", "--pull"] and pulls[0][-2:] == ["pull", "--ignore-buildable"]
    assert fake.index(lambda argv: argv == builds[0]) < fake.index(lambda argv: argv == pulls[0])
    inspected = fake.matching(lambda argv: argv[3:5] == ["image", "inspect"])
    assert [argv[-1] for argv in inspected] == ["mactrl/gemini-web2api:local"]
    record = BuildRecordStore(manager.resolved.build_record_dir).read(stack.name)
    assert record is not None and record.image_ids == [IMAGE_ID]


def test_unresolved_build_anchors_block_the_build(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)

    def fingerprint(self, stack):
        return BuildFingerprintResult(stack=stack.name, digest=None, status="unverified_offline", inputs={},
                                      unresolved=["anchors:searxng-bridge"])

    monkeypatch.setattr(ContainerManager, "fingerprint", fingerprint)
    with manager, pytest.raises(ContainersError, match="build blocked"):
        manager.build_if_needed(manager.resolved.stack("search-rag"))
    assert not fake.matching(lambda argv: is_compose(argv, "build"))


def test_build_arguments_from_anchors_are_passed_to_compose(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    fixed_fingerprint(monkeypatch, build_args={"searxng-bridge": {"PIP_RESOLUTION_FINGERPRINT": "f" * 64}})
    with manager:
        manager.build_if_needed(manager.resolved.stack("search-rag"), force=True)
    built = fake.matching(lambda argv: is_compose(argv, "build"))
    assert built[0][-3:] == ["build", "--build-arg", "PIP_RESOLUTION_FINGERPRINT=" + "f" * 64]


def test_record_is_skipped_when_inputs_change_during_build(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    digests = iter([FP, OTHER_FP])

    def fingerprint(self, stack):
        return BuildFingerprintResult(stack=stack.name, digest=next(digests), status="verified", inputs={},
                                      unresolved=[])

    monkeypatch.setattr(ContainerManager, "fingerprint", fingerprint)
    with manager:
        step = manager.build_if_needed(manager.resolved.stack("search-rag"), force=True)
    assert "inputs changed during build" in step.detail
    assert BuildRecordStore(manager.resolved.build_record_dir).read("search-rag") is None


@pytest.mark.parametrize("inspect_exit", [0, 1])
def test_successful_build_without_fresh_image_id_does_not_publish_record(tmp_path, monkeypatch, inspect_exit):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    default_respond = responder(manager.resolved.data_root)

    def respond(argv):
        if argv[3:5] == ["image", "inspect"]:
            assert argv[-1] == "mactrl/search-rag:local"
            return result(argv, stdout=b"\n" if inspect_exit == 0 else IMAGE_ID.encode(), code=inspect_exit)
        return default_respond(argv)

    fake.respond = respond
    fingerprints = fixed_fingerprint(monkeypatch)
    with manager:
        step = manager.build_if_needed(manager.resolved.stack("search-rag"), force=True)
    assert step.status == "changed" and "image mactrl/search-rag:local not found" in step.detail
    assert fingerprints == ["search-rag", "search-rag"]
    assert fake.index(lambda argv: is_compose(argv, "build")) < fake.index(
        lambda argv: argv[3:5] == ["image", "inspect"]
    )
    assert BuildRecordStore(manager.resolved.build_record_dir).read("search-rag") is None


# ----- drain-safe replacement -------------------------------------------------------------------

def test_upgrade_recovers_frontdoor_then_prepares_images_then_replaces_through_the_hook(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, GATEWAY)
    fake.respond = responder(manager.resolved.data_root)
    fixed_fingerprint(monkeypatch)
    monkeypatch.setattr(lifecycle, "link_orbstack_cli", lambda app, home: [])
    with manager:
        manager.upgrade()
    recover = fake.index(lambda argv: argv[:2] == [HOOK, "recover"])
    build = fake.index(lambda argv: is_compose(argv, "build", "--pull"))
    pull = fake.index(lambda argv: is_compose(argv, "pull", "--ignore-buildable"))
    running = fake.index(lambda argv: is_compose(argv, "ps", "--services"))
    replace = fake.index(lambda argv: argv[:2] == [HOOK, "drain-update"])
    assert recover < build < pull < running < replace
    replace_argv, replace_kwargs = fake.calls[replace]
    state_dir = manager.resolved.data_root / ".deploy" / "gateway"
    compose_file = str(manager.resolved.stack("gateway").compose_file)
    # The release controller receives only the compose selection; it appends its own subcommands.
    assert replace_argv == [HOOK, "drain-update", "--state-dir", str(state_dir), "--docker-context", "orbstack",
                            "--", "--file", compose_file, "--project-name=mactrl-gateway"]
    recover_argv = fake.calls[recover][0]
    assert recover_argv[:7] == [HOOK, "recover", "--state-dir", str(state_dir), "--docker-context", "orbstack",
                                "--start"]
    assert replace_kwargs["env"]["DOCKER_CONTEXT"] == "orbstack"
    assert replace_kwargs["env"]["PLATFORM_DATA_ROOT"] == str(manager.resolved.data_root)
    assert replace_kwargs["env"]["HOST_TZ"] == "America/Chicago" and replace_kwargs["env"]["SHARED"] == "1"
    # The drain-controlled stack is never started by a plain compose up.
    assert not fake.matching(lambda argv: argv[0] == "docker" and is_compose(argv, "up"))
    # Undeclared projects with the platform prefix are removed; others are untouched.
    downs = fake.matching(lambda argv: "down" in argv)
    assert downs == [["docker", "--context", "orbstack", "compose", "--project-name=mactrl-retired", "down",
                      "--remove-orphans", "--volumes"]]
    assert fake.matching(lambda argv: argv[3:4] == ["rmi"]) == [["docker", "--context", "orbstack", "rmi", "old/thing:1"]]
    assert [step.name for step in manager.steps][-1] == "health:gateway"


@pytest.mark.parametrize("build, running, unchanged, dry_run, prune_expected", [
    pytest.param(True, True, False, False, True, id="build-and-replace"),
    pytest.param(True, False, False, False, True, id="build-only"),
    pytest.param(False, True, False, False, True, id="replace-only"),
    pytest.param(False, True, True, False, False, id="unchanged"),
    pytest.param(True, True, False, True, False, id="dry-run"),
])
def test_targeted_upgrade_only_prunes_dangling_images_and_old_cache_after_changes(
    tmp_path, monkeypatch, build, running, unchanged, dry_run, prune_expected,
):
    manager, fake = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True}}, dry_run=dry_run)
    base = responder(manager.resolved.data_root, running=("gateway",) if running else ())

    def respond(argv):
        if argv[:2] == [HOOK, "drain-update"] and unchanged:
            return b'{"event":"deployment_result","phase":"unchanged"}'
        if argv[3:4] == ["images"]:
            return b"mactrl/gateway:local\nsearch-rag:previous\nunrelated:stopped\n"
        return base(argv)

    fake.respond = respond
    fixed_fingerprint(monkeypatch)
    if not build:
        BuildRecordStore(manager.resolved.build_record_dir).write(
            "gateway", BuildRecord(fingerprint=FP, image_ids=[IMAGE_ID], built_at=NOW - DAY),
        )
    with manager:
        steps = manager.upgrade(["gateway"])

    assert not fake.matching(lambda argv: stack_of(argv) not in (None, "gateway"))
    assert not fake.matching(lambda argv: argv[3:4] in (["images"], ["rmi"]) or is_compose(argv, "down"))
    assert not fake.matching(lambda argv: argv[3:4] == ["ps"] and "--format" in argv)
    prunes = fake.matching(lambda argv: len(argv) > 4 and argv[4] == "prune")
    if prune_expected:
        assert prunes == [
            ["docker", "--context", "orbstack", "image", "prune", "--force"],
            ["docker", "--context", "orbstack", "builder", "prune", "--force", "--filter", "until=72h"],
        ]
        assert [step.name for step in steps if step.name.startswith("cleanup:")] == ["cleanup:light"]
        image_prune = fake.index(lambda argv: argv == prunes[0])
        if build:
            assert fake.index(lambda argv: is_compose(argv, "build", "--pull")) < image_prune
        if running:
            assert fake.index(lambda argv: argv[:2] == [HOOK, "drain-update"]) < image_prune
    else:
        assert prunes == []
        assert not any(step.name.startswith("cleanup:") for step in steps)


def test_bootstrap_and_deploy_controls_use_the_release_controller_actions(tmp_path):
    manager, fake = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    with manager:
        with pytest.raises(ContainersError, match="publishes the port"):
            manager.bootstrap("gateway", "")
        with pytest.raises(ContainersError, match="not both"):
            manager.bootstrap("gateway", "legacy-frontdoor", fresh=True)
        manager.bootstrap("gateway", "legacy-frontdoor")
        manager.bootstrap("gateway", fresh=True)
        manager.deploy_control("status", "gateway")
        manager.deploy_control("rollback", "gateway")
        with pytest.raises(ContainersError, match="no deploy controller"):
            manager.deploy_control("status", "search-rag")
    hooks = fake.matching(lambda argv: argv[0] == HOOK)
    assert [argv[1] for argv in hooks] == ["bootstrap", "bootstrap", "status", "rollback"]
    assert hooks[0][6:8] == ["--incumbent", "legacy-frontdoor"]
    assert hooks[1][6:7] == ["--fresh"] and "--incumbent" not in hooks[1]
    assert manager.locks()[0]["stack"] == "gateway"


def test_env_discovers_cached_monorepo_source_dir_and_honors_explicit_overrides(tmp_path):
    manager, _ = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True}})
    plugins = manager.resolved.cache_dir.parent / "plugins"
    monorepo = plugins / "owner__mactrl"
    (monorepo / "packages" / "core").mkdir(parents=True)
    (monorepo / "packages" / "core" / "pyproject.toml").write_text("[project]\nname='mactrl-core'\n")
    (monorepo / "packages" / "gateway").mkdir(parents=True)
    (monorepo / "packages" / "gateway" / "Dockerfile").write_text("FROM scratch\n")

    with manager:
        gw_env = manager._env(manager.resolved.stack("gateway"), client=False)
        assert gw_env["MACTRL_SOURCE_DIR"] == str(monorepo.resolve())
        assert "GATEWAY_BUILD_CONTEXT" not in gw_env
        assert "FRONTDOOR_BUILD_CONTEXT" not in gw_env
        assert "SEARCH_RAG_BUILD_CONTEXT" not in gw_env

    # Explicit stack env override wins when set directly.
    override_manager, _ = make_manager(
        tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True, "env": {"SEARCH_RAG_BUILD_CONTEXT": "/explicit/rag"}}},
    )
    with override_manager:
        rag_env = override_manager._env(override_manager.resolved.stack("search-rag"), client=False)
        assert rag_env["SEARCH_RAG_BUILD_CONTEXT"] == "/explicit/rag"


def test_project_file_calls_ensure_local_before_reading(tmp_path, monkeypatch):
    import mpcontainers.projection as proj_mod
    from mpcontainers.specs import FileProjection

    src = tmp_path / "source.yml"
    src.write_text("key: value\n", encoding="utf-8")
    seen: list[Path] = []
    monkeypatch.setattr(proj_mod, "ensure_local", lambda path: seen.append(Path(path)) or False)
    data_root = tmp_path / "data"
    outcome = proj_mod.project_file(
        FileProjection(source=str(src), target_rel="projected/settings.yml"),
        data_root,
    )
    assert outcome == "written"
    assert seen == [src.resolve()]
    assert (data_root / "projected" / "settings.yml").read_text(encoding="utf-8") == "key: value\n"


def test_gateway_without_deploy_hook_is_refused(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"gateway": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    with manager, pytest.raises(ContainersError, match="drain-safe deploy hook"):
        manager.replace(manager.resolved.stack("gateway"))
    assert not fake.matching(lambda argv: is_compose(argv, "up"))


def test_failed_hook_stops_the_update_with_its_output(tmp_path, monkeypatch):
    def respond(argv):
        if argv[:2] == [HOOK, "drain-update"]:
            return result(argv, b'{"event":"drain_timeout"}', code=1)
        return base(argv)

    manager, fake = make_manager(tmp_path, None, GATEWAY)
    base = responder(manager.resolved.data_root, deployed=())
    fake.respond = respond
    fixed_fingerprint(monkeypatch)
    monkeypatch.setattr(lifecycle, "link_orbstack_cli", lambda app, home: [])
    with manager, pytest.raises(ContainersError, match="drain_timeout"):
        manager.upgrade()
    assert not fake.matching(lambda argv: "prune" in argv)


def test_health_failure_reports_frontdoor_status_found_by_labels(tmp_path, monkeypatch):
    def respond(argv):
        if argv[3:4] == ["exec"]:
            assert argv[4:] == ["abc123abc123", "/frontdoor", "ctl", "status"]
            return b'{"state":"holding","owner":"","worker_generation":""}'
        return base(argv)

    manager, fake = make_manager(tmp_path, None, GATEWAY, http_status=lambda url, timeout: 0)
    base = responder(manager.resolved.data_root)
    fake.respond = respond
    with manager, pytest.raises(ContainersError, match="HTTP 000.*holding"):
        manager._daemon_ready = True
        manager.verify_health()
    lookup = fake.matching(lambda argv: "label=com.docker.compose.service=frontdoor" in argv)
    assert lookup and "label=com.docker.compose.project=mactrl-gateway" in lookup[0]


def test_not_deployed_gateway_skips_recovery_and_health(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, GATEWAY)
    fake.respond = responder(manager.resolved.data_root, running=(), deployed=())
    fixed_fingerprint(monkeypatch)
    monkeypatch.setattr(lifecycle, "link_orbstack_cli", lambda app, home: [])
    with manager:
        manager.upgrade()
    assert not fake.matching(lambda argv: argv[0] == HOOK)
    statuses = {step.name: step.status for step in manager.steps}
    assert statuses["frontdoor-recover"] == "skipped" and statuses["health:gateway"] == "skipped"


def test_up_service_refuses_drain_controlled_stacks_and_runs_local_refresh(tmp_path):
    secret = tmp_path / "gateway.env"
    secret.write_text("CPA_API_KEY=token-123\n")
    secret.chmod(0o600)
    projection = {"secret": {"name": "cpa", "source": "dotenv_key", "location": str(secret), "key": "CPA_API_KEY",
                             "require_mode_0600": True},
                  "target_dir": "search-rag/cpa-key", "filename": "cpa.env", "dotenv_key": "CPA_API_KEY"}
    manager, fake = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True,
                                                                           "secret_projections": [projection]}})
    fake.respond = responder(manager.resolved.data_root)
    with manager:
        with pytest.raises(ContainersError, match="bypass the deploy controller"):
            manager.up_service("gateway", "gateway")
        with pytest.raises(ContainersError, match="no service"):
            manager.up_service("search-rag", "missing")
        manager.up_service("search-rag", "searxng-bridge")
    up = fake.matching(lambda argv: is_compose(argv, "up"))
    assert up[0][-7:] == ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "searxng-bridge"]
    projected = manager.resolved.data_root / "search-rag" / "cpa-key" / "cpa.env"
    assert projected.read_text() == "CPA_API_KEY=token-123\n"


def test_explicit_up_rejects_manual_build_stacks_in_a_group(tmp_path):
    manager, fake = make_manager(tmp_path, None, {"aistudio2api": {"enabled": True, "policy": "manual-build"},
                                                  "search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root)
    with manager, pytest.raises(ContainersError, match="on their own"):
        manager.up(["aistudio2api", "search-rag"])
    assert not fake.matching(lambda argv: is_compose(argv, "up"))


# ----- host reservation -------------------------------------------------------------------------

def test_reservation_refuses_another_host_until_unlocked(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}}, host="host-b")
    fake.respond = responder(manager.resolved.data_root)
    stack = manager.resolved.stack("search-rag")
    other = ComposeRunner(manager.resolved.lock_dir, host=lambda: "host-a", clock=lambda: NOW)
    other.acquire(stack)
    with manager:
        with pytest.raises(HostLockError, match="host-a"):
            manager.replace(stack)
        assert not fake.matching(lambda argv: is_compose(argv, "up"))
        record = manager.locks()[0]
        assert record["host"] == "host-a" and record["stack"] == "search-rag"
        manager.unlock(["search-rag"])
        manager.replace(stack)
    assert manager.locks()[0]["host"] == "host-b"


def test_down_releases_the_reservation_only_after_the_project_is_empty(tmp_path):
    leftover = {"value": True}

    def respond(argv):
        if argv[3:4] == ["ps"] and "--quiet" in argv and "--all" in argv:
            return b"abc123abc123\n" if leftover["value"] else b""
        return base(argv)

    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    base = responder(manager.resolved.data_root)
    fake.respond = respond
    stack = manager.resolved.stack("search-rag")
    with manager:
        manager.reserve(stack)
        with pytest.raises(RuntimeError, match="left containers"):
            manager.down(["search-rag"])
        assert manager.locks()
        leftover["value"] = False
        manager.down(["search-rag"])
    assert manager.locks() == []


def test_unlock_requires_names(tmp_path):
    manager, _ = make_manager(tmp_path, None, {})
    with manager, pytest.raises(ContainersError, match="at least one"):
        manager.unlock([])


# ----- runtime setup ----------------------------------------------------------------------------

def test_sync_creates_data_dirs_from_compose_models_and_projects_secrets(tmp_path, monkeypatch):
    secret = tmp_path / "gateway.env"
    secret.write_text("CPA_API_KEY=token-123\n")
    secret.chmod(0o600)
    projection = {"secret": {"name": "cpa", "source": "dotenv_key", "location": str(secret), "key": "CPA_API_KEY"},
                  "target_dir": "search-rag/cpa-key", "filename": "cpa.env", "dotenv_key": "CPA_API_KEY"}
    manager, fake = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True,
                                                                           "secret_projections": [projection]}})
    fake.respond = responder(manager.resolved.data_root)
    xbin = tmp_path / "OrbStack.app" / "Contents" / "MacOS" / "xbin"
    xbin.mkdir(parents=True)
    for tool in ("docker", "orbctl", "docker-compose"):
        (xbin / tool).write_text("#!/bin/sh\n")
        (xbin / tool).chmod(0o755)
    with manager:
        manager.sync()
    root = manager.resolved.data_root
    for directory in (root, root / "gateway", root / "search-rag" / "cache", root / ".locks"):
        assert directory.is_dir() and stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert not (root / "etc").exists()
    assert stat.S_IMODE((root / "search-rag" / "cpa-key").stat().st_mode) == 0o700
    projected = root / "search-rag" / "cpa-key" / "cpa.env"
    assert stat.S_IMODE(projected.stat().st_mode) == 0o600
    home = manager.resolved.home
    assert os.readlink(home / ".local" / "bin" / "docker") == str(xbin / "docker")
    assert os.readlink(home / ".docker" / "cli-plugins" / "docker-compose") == str(xbin / "docker-compose")
    assert json.loads((home / ".docker" / "daemon.json").read_text()) == {"features": {"buildkit": True}}
    assert json.loads((home / ".docker" / "config.json").read_text()) == {}
    # A second sync changes nothing.
    manager2, fake2 = make_manager(tmp_path, None, {**GATEWAY, "search-rag": {"enabled": True,
                                                                             "secret_projections": [projection]}})
    fake2.respond = responder(root)
    inode = projected.stat().st_ino
    with manager2:
        steps = manager2.sync()
    assert [step.status for step in steps] == ["ok", "ok", "ok"] and projected.stat().st_ino == inode


def test_secret_projection_is_private_inode_stable_and_rejects_unsafe_values(tmp_path):
    source = tmp_path / "source.env"
    source.write_text("CPA_API_KEY=abc\n")
    source.chmod(0o600)
    ref = SecretRef(name="cpa", source="dotenv_key", location=str(source), key="CPA_API_KEY")
    spec = SecretProjection(secret=ref, target_dir="bridge/key", filename="cpa.env", dotenv_key="CPA_API_KEY")
    broker = CredentialBroker(env={})
    assert project_secret(spec, tmp_path / "root", broker=broker) == "written"
    target = tmp_path / "root" / "bridge" / "key" / "cpa.env"
    inode = target.stat().st_ino
    assert project_secret(spec, tmp_path / "root", broker=broker) == "unchanged" and target.stat().st_ino == inode
    source.write_text("CPA_API_KEY=has\"quote\n")
    with pytest.raises(ProjectionError, match="literal HTTP token") as caught:
        project_secret(spec, tmp_path / "root", broker=broker)
    assert "quote" not in str(caught.value)
    assert target.read_text() == "CPA_API_KEY=abc\n"
    source.write_text("OTHER=1\n")
    assert project_secret(spec, tmp_path / "root", broker=broker, allow_missing=True) == "missing"
    with pytest.raises(ProjectionError, match="missing"):
        project_secret(spec, tmp_path / "root", broker=broker)
    # Legacy/migrated caller-owned 0755 directories are tightened to 0700 in place (D-40).
    proj_dir = tmp_path / "root" / "bridge" / "key"
    proj_dir.chmod(0o755)
    source.write_text("CPA_API_KEY=new\n")
    assert project_secret(spec, tmp_path / "root", broker=broker) == "written"
    assert (proj_dir.stat().st_mode & 0o777) == 0o700
    assert target.read_text() == "CPA_API_KEY=new\n"
    # Symlinks are still rejected unconditionally.
    decoy_target = tmp_path / "decoy"
    decoy_target.mkdir(mode=0o700)
    symlink_spec = SecretProjection(secret=ref, target_dir="bridge/sym", filename="cpa.env", dotenv_key="CPA_API_KEY")
    (tmp_path / "root" / "bridge" / "sym").symlink_to(decoy_target)
    with pytest.raises(ProjectionError, match="mode 0700"):
        project_secret(symlink_spec, tmp_path / "root", broker=broker)


def test_keychain_probe_falls_back_to_a_credential_free_config_and_cleans_up(tmp_path):
    home = tmp_path / "home"
    (home / ".docker" / "cli-plugins").mkdir(parents=True)
    (home / ".docker" / "contexts" / "meta").mkdir(parents=True)
    (home / ".docker" / "config.json").write_text('{"credsStore":"probe"}')
    bindir = tmp_path / "bin"
    bindir.mkdir()
    helper = bindir / "docker-credential-probe"
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return result(argv, code=1)

    chooser = DockerConfigChooser(home, path=str(bindir), runner=run)
    selected = chooser.select()
    assert calls[0][0] == [str(helper), "get"] and calls[0][1]["max_output_bytes"] == 0
    assert calls[0][1]["input_bytes"] == b"https://index.docker.io/v1/\n" and calls[0][1]["timeout"] == 5.0
    assert selected.anonymous and json.loads((selected.config_dir / "config.json").read_text()) == {
        "credsStore": "nostore"}
    assert (selected.config_dir / "contexts" / "meta").is_dir()
    assert os.readlink(selected.config_dir / "cli-plugins") == str(home / ".docker" / "cli-plugins")
    assert selected.path_prefix == (str(selected.config_dir / "bin"),)
    assert chooser.select() is selected and len(calls) == 1
    chooser.close()
    assert not selected.config_dir.exists()

    usable = DockerConfigChooser(home, path=str(bindir), runner=lambda argv, **kw: result(argv))
    assert usable.select().config_dir == home / ".docker" and not usable.select().anonymous


def test_host_tz_prefers_override_then_environment_then_localtime_link():
    link = lambda path: "/var/db/timezone/zoneinfo/Europe/Berlin"  # noqa: E731
    assert detect_host_tz("Asia/Tokyo", environ={"HOST_TZ": "UTC"}, readlink=link) == "Asia/Tokyo"
    assert detect_host_tz(None, environ={"HOST_TZ": "America/Denver"}, readlink=link) == "America/Denver"
    assert detect_host_tz(None, environ={}, readlink=link) == "Europe/Berlin"

    def missing(path):
        raise OSError

    assert detect_host_tz(None, environ={}, readlink=missing) == "UTC"
    assert detect_host_tz(None, environ={}, readlink=lambda path: "/etc/elsewhere") == "UTC"


def test_settings_reject_unknown_stacks_and_gate_inactive_modules(tmp_path):
    from pydantic import ValidationError

    base = {"state_dir": "~/state", "cache_dir": "~/cache", "enabled_modules": ["containers"]}
    with pytest.raises(ValidationError, match="Unknown container stack"):
        ProfileView(**base, containers={"stacks": {"rag": {"enabled": True}}})
    view = ProfileView(**base, containers={"stacks": {"graphiti": {"enabled": True, "module": "knowledge"}}})
    resolved = resolve_profile(view, home=tmp_path, environ={}, readlink=lambda p: "/x")
    assert not resolved.stack("graphiti").enabled  # gated by an inactive module
    assert resolved.data_root == tmp_path / "state" / "containers"


# ----- orchestrator entry -----------------------------------------------------------------------

def test_run_phase_without_module_has_no_effects(tmp_path):
    def forbidden(argv, **kwargs):
        raise AssertionError(argv)

    profile = {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
               "enabled_modules": ["core"], "containers": {"stacks": {"graphiti": {"enabled": True}}}}
    outcome = run_docker_phase(profile, ports=Ports(run=forbidden), home=tmp_path)
    assert outcome.ok and outcome.skipped and outcome.steps == []
    assert not (tmp_path / "state").exists()


def test_run_phase_dry_run_plans_without_mutations(tmp_path, monkeypatch):
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    data_root = tmp_path / "state" / "containers"
    fake = FakeDocker(responder(data_root))
    fixed_fingerprint(monkeypatch)
    profile = {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
               "enabled_modules": ["containers"],
               "containers": {"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "Missing.app"),
                              "stacks": GATEWAY}}
    outcome = run_docker_phase(profile, dry_run=True, ports=Ports(run=fake, environ={"PATH": "/usr/bin"},
                                                           http_status=lambda url, timeout: 200),
                        home=tmp_path / "home")
    mutating = {"build", "pull", "up", "down", "rmi", "prune", "exec"}
    assert not [argv for argv, _ in fake.calls if mutating & set(argv)]
    assert not fake.matching(lambda argv: argv[0] == HOOK)
    assert not data_root.exists() and not (tmp_path / "home" / ".docker").exists()
    planned = {step.name for step in outcome.steps if step.status == "planned"}
    assert {"build:gateway", "replace:gateway", "frontdoor-recover"} <= planned
    assert any(step.name == "orbstack-cli" and step.status == "warning" for step in outcome.steps)
    assert outcome.ok is True


def test_run_phase_reports_the_failing_step(tmp_path, monkeypatch):
    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    profile = {"state_dir": str(tmp_path / "state"), "cache_dir": str(tmp_path / "cache"),
               "enabled_modules": ["containers"],
               "containers": {"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "Missing.app"),
                              "stacks": {"aistudio2api": {"enabled": True}}}}
    outcome = run_docker_phase(profile, ports=Ports(run=FakeDocker(), environ={"PATH": "/usr/bin"}), home=tmp_path / "home")
    assert not outcome.ok and "Compose configuration for aistudio2api" in outcome.error
    assert outcome.steps[-1].status == "failed"
    # A missing OrbStack is a visible warning on the link steps, not the failure.
    assert {(step.name, step.status) for step in outcome.steps[:2]} == {("orbstack-cli", "warning"),
                                                                        ("docker-config", "warning")}
    assert "OrbStack is not installed" in outcome.steps[0].detail


def test_missing_orbstack_warns_on_links_but_daemon_start_fails_clearly(tmp_path):
    manager, fake = make_manager(tmp_path, lambda argv: result(argv, code=1), {"aistudio2api": {"enabled": True}})
    with manager:
        assert manager.ensure_cli().status == "warning"
        assert manager.sync_config().status == "warning"
        with pytest.raises(ContainersError, match="OrbStack is not installed"):
            manager.ensure_daemon()
    # The adapter never tried `open` or `orbctl start` for an application that does not exist.
    assert not fake.matching(lambda argv: argv[0] in ("open", "orbctl"))


def test_vm_owner_line_flags_a_foreign_responsible_process(tmp_path):
    from mpcontainers.runtime import orbstack_vm_owner

    app = tmp_path / "OrbStack.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    listing = (b"  101 /usr/sbin/syslogd\n"
               b"  202 " + str(app).encode() + b"/Contents/Frameworks/OrbStack Helper.app/Contents/MacOS/"
               b"OrbStack Helper vmgr -handoff\n")
    fake = FakeDocker(lambda argv: listing if argv[0] == "/bin/ps" else None)
    gui = str(app / "Contents" / "MacOS" / "OrbStack")
    paths = {7: os.path.realpath(gui), 8: "/Applications/Claude.app/Contents/MacOS/Claude"}
    owned = orbstack_vm_owner(str(app), runner=fake, responsible=lambda pid: 7, executable=paths.get)
    assert owned.startswith("vmgr=202 responsible=7 (") and owned.endswith(" ok")
    foreign = orbstack_vm_owner(str(app), runner=fake, responsible=lambda pid: 8, executable=paths.get)
    assert foreign == "vmgr=202 responsible=8 (/Applications/Claude.app/Contents/MacOS/Claude) NOT-ORBSTACK-APP"
    none = FakeDocker(lambda argv: b"  101 /usr/sbin/syslogd\n")
    assert orbstack_vm_owner(str(app), runner=none, responsible=lambda pid: 7, executable=paths.get) == "vmgr not found"


def test_daemon_start_reports_a_foreign_vm_owner_as_a_warning(tmp_path, monkeypatch):
    manager, fake = make_manager(tmp_path, None, {"aistudio2api": {"enabled": True}})
    xbin = tmp_path / "OrbStack.app" / "Contents" / "MacOS" / "xbin"
    xbin.mkdir(parents=True)
    started = []

    def respond(argv):
        if argv[:2] == ["orbctl", "status"]:
            return b"Running\n" if started else b"Stopped\n"
        if argv[0] == "open":
            started.append(1)
            return b""
        if argv[3:5] == ["info", "--format"]:
            return b"29.0.0\n" if started else result(argv, code=1)
        return None

    fake.respond = respond
    manager.ports.owner_probe = lambda: "vmgr=1 responsible=2 (/bin/zsh) NOT-ORBSTACK-APP"
    monkeypatch.setattr("mpcontainers.compose.time.sleep", lambda seconds: None)
    with manager:
        step = manager.ensure_daemon()
    assert step.status == "warning" and "NOT-ORBSTACK-APP" in step.detail


LEGACY_IMAGES = {
    "mactrl/gateway:local": None,
    "vpnbox:latest": {"com.legacy.owner": "vpnbox", "com.legacy.inputs": "2b30"},
    "legacy_graphiti-graphiti:latest": {"com.docker.compose.project": "legacy_graphiti"},
    "tool:latest": {"org.macos-platform.owner": "tool"},
    "old/thing:1": None,
    "broken:1": "fail",
}


def image_responder(data_root, images=LEGACY_IMAGES):
    base = responder(data_root)

    def respond(argv):
        if argv[3:4] == ["images"]:
            return "\n".join(images).encode() + b"\n"
        if argv[3:5] == ["image", "inspect"] and "{{json .Config.Labels}}" in argv:
            labels = images[argv[-1]]
            return result(argv, code=1) if labels == "fail" else json.dumps(labels).encode()
        return base(argv)

    return respond


def legacy_manager(tmp_path, legacy):
    manager, fake = make_manager(tmp_path, None, GATEWAY)
    settings = manager.settings.model_copy(update={"legacy": manager.settings.legacy.model_copy(update=legacy)})
    manager.settings = settings
    fake.respond = image_responder(manager.resolved.data_root)
    return manager, fake


def test_cleanup_keeps_unmigrated_legacy_owner_and_rollback_images(tmp_path):
    """An on-demand image with only the legacy owner label and no container must survive cleanup."""
    manager, fake = legacy_manager(tmp_path, {"owner_labels": ["com.legacy.owner"], "project_prefix": "legacy_"})
    with manager:
        steps = manager.cleanup("light")
    removed = [argv[-1] for argv in fake.matching(lambda argv: argv[3:4] == ["rmi"])]
    assert removed == ["old/thing:1"]
    detail = next(step for step in steps if step.name == "cleanup:images").detail
    assert "vpnbox:latest (legacy owner vpnbox not yet migrated)" in detail
    assert "legacy_graphiti-graphiti:latest (rollback image of legacy project legacy_graphiti)" in detail
    assert "tool:latest (owned by tool)" in detail
    assert "broken:1: label check failed; kept" in detail


def test_cleanup_releases_legacy_images_only_after_explicit_migration(tmp_path):
    manager, fake = legacy_manager(tmp_path, {"owner_labels": ["com.legacy.owner"], "project_prefix": "legacy_",
                                              "migrated_owners": ["vpnbox"], "keep_project_images": False})
    with manager:
        manager.cleanup("light")
    removed = sorted(argv[-1] for argv in fake.matching(lambda argv: argv[3:4] == ["rmi"]))
    assert removed == ["legacy_graphiti-graphiti:latest", "old/thing:1", "vpnbox:latest"]


def test_cleanup_without_legacy_declaration_would_remove_the_legacy_image(tmp_path):
    """Negative control: the protection comes from the declared legacy label, not from an accident."""
    manager, fake = legacy_manager(tmp_path, {})
    with manager:
        manager.cleanup("light")
    removed = [argv[-1] for argv in fake.matching(lambda argv: argv[3:4] == ["rmi"])]
    assert "vpnbox:latest" in removed and "broken:1" not in removed


def test_projection_keeps_lock_files_out_of_mounted_directories_and_generates_once(tmp_path):
    """Mounted projection directories must hold only the secret file; generated secrets stay stable across syncs."""
    broker = CredentialBroker(env={"CPA_KEY": "cpa-token", "VERTEX_VK": '{"key":"vk-1"}'})
    cpa = SecretProjection(secret=SecretRef(name="cpa", source="env", location="CPA_KEY"),
                           target_dir="search-rag/cpa-key", filename="cpa.env", render="dotenv",
                           dotenv_key="CPA_API_KEY")
    vk = SecretProjection(secret=SecretRef(name="vk", source="env", location="VERTEX_VK"),
                          target_dir="search-rag/vertex-vk", filename="vertex-api.virtual-key.json", render="raw")
    generated = SecretProjection(generate_bytes=32, target_dir="search-rag/searxng-secret", filename="searxng.env",
                                 render="dotenv", dotenv_key="SEARXNG_SECRET")
    root = tmp_path / "data"
    assert project_secret(cpa, root, broker=broker) == "written"
    assert project_secret(vk, root, broker=broker) == "written"
    assert project_secret(generated, root, broker=broker) == "written"

    assert [p.name for p in (root / "search-rag" / "cpa-key").iterdir()] == ["cpa.env"]
    assert [p.name for p in (root / "search-rag" / "vertex-vk").iterdir()] == ["vertex-api.virtual-key.json"]
    assert [p.name for p in (root / "search-rag" / "searxng-secret").iterdir()] == ["searxng.env"]
    assert list((root / ".locks" / ".projections").glob("*.lock"))

    target = root / "search-rag" / "searxng-secret" / "searxng.env"
    first_bytes = target.read_bytes()
    first_ino = target.stat().st_ino
    assert first_bytes.startswith(b"SEARXNG_SECRET=") and len(first_bytes.strip().split(b"=", 1)[1]) == 64
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert project_secret(generated, root, broker=broker) == "unchanged"
    assert target.read_bytes() == first_bytes and target.stat().st_ino == first_ino
    # Corrupting the generated file causes the next sync to replace it cleanly.
    target.write_text("CORRUPT\n")
    assert project_secret(generated, root, broker=broker) == "written"
    assert target.read_bytes().startswith(b"SEARXNG_SECRET=")


def test_secret_projection_requires_exactly_one_source_or_generator():
    with pytest.raises(ValueError, match="exactly one"):
        SecretProjection(target_dir="d", filename="f", render="raw")
    with pytest.raises(ValueError, match="exactly one"):
        SecretProjection(secret=SecretRef(name="x", source="env", location="X"), generate_bytes=32,
                         target_dir="d", filename="f", render="raw")


def test_file_projection_leaves_no_lock_beside_the_mounted_file(tmp_path):
    from mpcontainers.projection import project_file
    from mpcontainers.specs import FileProjection

    root = tmp_path / "data"
    mounted_dir = root / "mounted"
    mounted_dir.mkdir(parents=True)
    target = mounted_dir / "policy.json"
    target.write_text("{}\n")
    inode = target.stat().st_ino
    source = tmp_path / "source.json"
    payload = b'{"ok":true}\n'
    source.write_bytes(payload)
    spec = FileProjection(source=str(source), target_rel="mounted/policy.json", file_mode=0o640)

    assert project_file(spec, root) == "written"
    assert target.read_bytes() == payload and target.stat().st_ino == inode
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert list(mounted_dir.iterdir()) == [target]
    assert list((root / ".locks" / ".projections").glob("*.lock"))


def test_p0_08_gateway_routes_seed_has_nonempty_routes_and_no_forbidden_keys():
    """P0-08 (D-03): fresh-machine routes.yaml seed satisfies RoutesDocument schema (no extra keys, non-empty routes)."""
    import yaml
    from mpcontainers.lifecycle import _GATEWAY_SETTINGS_SEEDS

    doc = yaml.safe_load(_GATEWAY_SETTINGS_SEEDS["routes.yaml"].decode("utf-8"))
    assert isinstance(doc, dict)
    assert set(doc) == {"routes"}
    assert isinstance(doc["routes"], dict) and len(doc["routes"]) >= 1
    default_entries = doc["routes"]["default"]
    assert isinstance(default_entries, list) and len(default_entries) >= 1
    assert default_entries[0]["upstream"] == "claude/claude-sonnet-4-5"
    assert default_entries[0]["provider"] == "anthropic"


def test_file_projection_preserves_bind_mount_inode_and_auto_projects_bundled_assets(tmp_path):
    from mpcontainers.catalog import default_assets_dir
    from mpcontainers.projection import project_file
    from mpcontainers.specs import FileProjection

    src = tmp_path / "settings.yml"
    src.write_text("general:\n  debug: false\n", encoding="utf-8")
    data_root = tmp_path / "data"
    proj = FileProjection(source=str(src), target_rel="projected/search-rag/searxng-settings.yml", file_mode=0o644)

    assert project_file(proj, data_root) == "written"
    target = data_root / "projected" / "search-rag" / "searxng-settings.yml"
    assert target.read_text() == "general:\n  debug: false\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    first_ino = target.stat().st_ino

    # Unchanged bytes: no rewrite, same inode.
    assert project_file(proj, data_root) == "unchanged"
    assert target.stat().st_ino == first_ino

    # Changed bytes: updated IN PLACE via bind_mount_inplace so inode NEVER changes!
    src.write_text("general:\n  debug: true\n", encoding="utf-8")
    assert project_file(proj, data_root) == "written"
    assert target.read_text() == "general:\n  debug: true\n"
    assert target.stat().st_ino == first_ino

    # Bundled assets project cleanly from asset:<rel> (including images/bifrost-housekeeper fallback).
    assets = default_assets_dir()
    for rel, target_rel, mode in (
        ("asset:compose/bifrost-housekeeping.sh", "projected/bifrost/bifrost-housekeeping.sh", 0o755),
        ("asset:images/bifrost-housekeeper/bifrost-housekeeping.sh", "projected/bifrost/bifrost-housekeeping-alt.sh", 0o755),
        ("asset:images/graphiti/config/config.yaml", "projected/graphiti/config/config.yaml", 0o644),
        ("asset:images/aistudio2api/init-env.sh", "projected/aistudio2api/init-env.sh", 0o755),
    ):
        fp = FileProjection(source=rel, target_rel=target_rel, file_mode=mode)
        assert project_file(fp, data_root, assets_dir=assets) == "written"
        out_path = data_root / target_rel
        assert out_path.is_file() and out_path.stat().st_size > 0
        assert stat.S_IMODE(out_path.stat().st_mode) == mode

    # Verify sync_stacks projects bundled assets for enabled stacks without creating a directory at a file mount target.
    real_assets = default_assets_dir()
    view = ProfileView(
        state_dir=str(tmp_path / "state2"),
        cache_dir=str(tmp_path / "cache2"),
        enabled_modules=["containers"],
        containers={
            "compose_dir": str(real_assets / "compose"),
            "orbstack_app": str(tmp_path / "OrbStack.app"),
            "stacks": {
                "bifrost": {"enabled": True},
                "graphiti": {"enabled": True},
                "aistudio2api": {"enabled": True},
            },
        },
    )
    resolved = resolve_profile(view, home=tmp_path / "home2", environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")
    root2 = resolved.data_root

    def multi_model(argv):
        if is_compose(argv, "config", "json"):
            name = stack_of(argv)
            if name == "bifrost":
                return json.dumps({
                    "name": "mactrl-bifrost",
                    "services": {
                        "bifrost-housekeeper": {
                            "volumes": [
                                {"type": "bind", "source": str(root2 / "projected/bifrost/bifrost-housekeeping.sh"),
                                 "target": "/housekeeping.sh"},
                                {"type": "bind", "source": str(root2 / "bifrost-snapshots"), "target": "/snapshots"},
                            ]
                        }
                    },
                }).encode()
            if name == "graphiti":
                return json.dumps({
                    "name": "mactrl-graphiti",
                    "services": {
                        "graphiti": {
                            "volumes": [
                                {"type": "bind", "source": str(root2 / "graphiti/data"), "target": "/var/lib/falkordb/data"},
                                {"type": "bind", "source": str(root2 / "projected/graphiti/config"), "target": "/app/mcp/config"},
                            ]
                        }
                    },
                }).encode()
            if name == "aistudio2api":
                return json.dumps({
                    "name": "mactrl-aistudio2api",
                    "services": {
                        "aistudio2api": {
                            "volumes": [
                                {"type": "bind", "source": str(root2 / "aistudio2api"), "target": "/data"},
                                {"type": "bind", "source": str(root2 / "projected/aistudio2api"), "target": "/opt/a2a-init"},
                            ]
                        },
                        "gemini-web2api": {
                            "volumes": [
                                {"type": "bind", "source": str(root2 / "gemini-web2api"), "target": "/data"},
                                {"type": "bind", "source": str(root2 / "projected/gemini-web2api"), "target": "/opt/gw2a-init"},
                            ]
                        },
                    },
                }).encode()
        return None

    fake = FakeDocker(multi_model)
    ports = Ports(run=fake, clock=lambda: NOW, sleep=lambda s: None, host=lambda: "host-a",
                  environ={"PATH": "/usr/bin:/bin", "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY": "/opt/ucp",
                           "MACTRL_PLUGIN_DIR_SEARXNG_RAG": "/opt/rag"})
    with ContainerManager(resolved, ports) as mgr:
        env = mgr._env()
        assert env["DOCKER_DATA_ROOT"] == str(root2)
        assert env["PLATFORM_DATA_ROOT"] == str(root2)
        assert "MACTRL_SOURCE_DIR" in env
        assert "GATEWAY_BUILD_CONTEXT" not in env
        assert "FRONTDOOR_BUILD_CONTEXT" not in env
        assert "SEARCH_RAG_BUILD_CONTEXT" not in env
        mgr.sync_stacks()
    assert (root2 / "projected" / "bifrost" / "bifrost-housekeeping.sh").is_file()
    assert (root2 / "projected" / "graphiti" / "config" / "config.yaml").is_file()
    assert (root2 / "projected" / "aistudio2api" / "init-env.sh").is_file()
    gemini_init = root2 / "projected/gemini-web2api/init-env.sh"
    assert gemini_init.read_bytes() == (real_assets / "images/gemini-web2api/init-env.sh").read_bytes()
    assert stat.S_IMODE(gemini_init.stat().st_mode) == 0o755
    assert (root2 / "gemini-web2api").is_dir() and not (root2 / "gemini-web2api/.env").exists()
    assert (root2 / "bifrost-snapshots").is_dir()


def test_p0_01_source_dir_resolves_all_three_dockerfiles_and_ignores_stale_plugin_dirs(tmp_path):
    """P0-01: MACTRL_SOURCE_DIR resolves gateway, frontdoor, and search-rag Dockerfiles on both explicit and fresh-Mac cache layouts, ignoring stale MACTRL_PLUGIN_DIR_*."""
    import yaml

    from mpcontainers.catalog import default_compose_dir

    def _make_monorepo(root: Path) -> Path:
        (root / "packages" / "core").mkdir(parents=True)
        (root / "packages" / "core" / "pyproject.toml").write_text("[project]\nname='mactrl-core'\n", encoding="utf-8")
        (root / "packages" / "gateway").mkdir(parents=True)
        (root / "packages" / "gateway" / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
        (root / "native" / "frontdoor").mkdir(parents=True)
        (root / "native" / "frontdoor" / "Dockerfile").write_text("FROM golang:1.23\n", encoding="utf-8")
        (root / "packages" / "integrations" / "search-rag").mkdir(parents=True)
        (root / "packages" / "integrations" / "search-rag" / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
        return root

    def _assert_compose_dockerfiles_exist(env: dict[str, str], expected_root: Path) -> None:
        assert env["MACTRL_SOURCE_DIR"] == str(expected_root.resolve())
        assert "GATEWAY_BUILD_CONTEXT" not in env
        assert "FRONTDOOR_BUILD_CONTEXT" not in env
        assert "SEARCH_RAG_BUILD_CONTEXT" not in env
        compose_root = default_compose_dir()
        gw_doc = yaml.safe_load((compose_root / "gateway.compose.yaml").read_text(encoding="utf-8"))
        rag_doc = yaml.safe_load((compose_root / "search-rag.compose.yaml").read_text(encoding="utf-8"))
        src = Path(env["MACTRL_SOURCE_DIR"])
        # Verify exact build.context + build.dockerfile resolution from compose defaults.
        assert "${GATEWAY_BUILD_CONTEXT:-${MACTRL_SOURCE_DIR" in gw_doc["services"]["gateway"]["build"]["context"]
        assert "${FRONTDOOR_BUILD_CONTEXT:-${MACTRL_SOURCE_DIR" in gw_doc["services"]["frontdoor"]["build"]["context"]
        assert "${SEARCH_RAG_BUILD_CONTEXT:-${MACTRL_SOURCE_DIR" in rag_doc["services"]["searxng-bridge"]["build"]["context"]
        assert (src / "packages" / "gateway" / "Dockerfile").is_file()
        assert (src / "native" / "frontdoor" / "Dockerfile").is_file()
        assert (src / "packages" / "integrations" / "search-rag" / "Dockerfile").is_file()

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")

    # 1. Explicit MACTRL_SOURCE_DIR + stale MACTRL_PLUGIN_DIR_* env vars present.
    explicit_repo = _make_monorepo(tmp_path / "explicit-mactrl")
    view = ProfileView(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache-explicit"),
        enabled_modules=["containers"],
        containers={"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app")},
    )
    resolved = resolve_profile(view, home=tmp_path / "home", environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")
    stale_env = {
        "PATH": "/usr/bin:/bin",
        "MACTRL_SOURCE_DIR": str(explicit_repo.resolve()),
        "MACTRL_PLUGIN_DIR_GATEWAY": "/nonexistent/plugins/gateway",
        "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY": "/nonexistent/plugins/ucp",
        "MACTRL_PLUGIN_DIR_SEARCHRAG": "/nonexistent/plugins/searchrag",
        "MACTRL_PLUGIN_DIR_SEARXNG_RAG": "/nonexistent/plugins/rag",
    }
    with ContainerManager(resolved, Ports(run=FakeDocker(), clock=lambda: NOW, sleep=lambda s: None, environ=stale_env)) as mgr:
        _assert_compose_dockerfiles_exist(mgr._env(), explicit_repo)

    # 2. Cold/fresh Mac without MACTRL_SOURCE_DIR: discovers cloned monorepo under <cache_dir>/plugins/example__mactrl.
    fresh_cache = tmp_path / "fresh-cache"
    cached_repo = _make_monorepo(fresh_cache / "plugins" / "example__mactrl")
    view_fresh = ProfileView(
        state_dir=str(tmp_path / "state-fresh"),
        cache_dir=str(fresh_cache),
        enabled_modules=["containers"],
        containers={"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app")},
    )
    resolved_fresh = resolve_profile(view_fresh, home=tmp_path / "home", environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")
    fresh_env = {
        "PATH": "/usr/bin:/bin",
        "MACTRL_PLUGIN_DIR_UNICLAUDEPROXY": str(cached_repo / "packages" / "gateway"),
        "MACTRL_PLUGIN_DIR_SEARXNG_RAG": str(cached_repo / "packages" / "integrations" / "search-rag"),
    }
    with ContainerManager(resolved_fresh, Ports(run=FakeDocker(), clock=lambda: NOW, sleep=lambda s: None, environ=fresh_env)) as mgr:
        _assert_compose_dockerfiles_exist(mgr._env(), cached_repo)

    # 3. Dev monorepo fallback via fixed parents[4] when neither env nor cache checkout exists.
    empty_cache = tmp_path / "empty-cache"
    view_dev = ProfileView(
        state_dir=str(tmp_path / "state-dev"),
        cache_dir=str(empty_cache),
        enabled_modules=["containers"],
        containers={"compose_dir": str(compose_dir), "orbstack_app": str(tmp_path / "OrbStack.app")},
    )
    resolved_dev = resolve_profile(view_dev, home=tmp_path / "home", environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")
    with ContainerManager(resolved_dev, Ports(run=FakeDocker(), clock=lambda: NOW, sleep=lambda s: None, environ={"PATH": "/usr/bin:/bin"})) as mgr:
        _assert_compose_dockerfiles_exist(mgr._env(), Path(__file__).resolve().parents[3])


def test_keep_images_preserves_unlabeled_local_images_during_cleanup(tmp_path):
    from pydantic import ValidationError

    base = {"state_dir": "~/state", "cache_dir": "~/cache", "enabled_modules": ["containers"]}
    with pytest.raises(ValidationError, match="keep_images"):
        ProfileView(**base, containers={"keep_images": ["   "]})
    with pytest.raises(ValidationError, match="keep_images"):
        ProfileView(**base, containers={"keep_images": ["bad\x00image"]})

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")
    view = ProfileView(
        state_dir=str(tmp_path / "state"),
        cache_dir=str(tmp_path / "cache"),
        enabled_modules=["containers"],
        containers={
            "compose_dir": str(compose_dir),
            "orbstack_app": str(tmp_path / "OrbStack.app"),
            "stacks": GATEWAY,
            "keep_images": ["my-builder:local", "plain-tool"],
        },
    )
    resolved = resolve_profile(view, home=tmp_path / "home", environ={"PATH": "/usr/bin:/bin"}, readlink=lambda p: "/x")
    base_respond = responder(resolved.data_root)

    def respond(argv):
        if argv[3:4] == ["images"]:
            return b"mactrl/gateway:local\nmy-builder:local\nplain-tool:latest\norphan/unwanted:1\n"
        return base_respond(argv)

    fake = FakeDocker(respond)
    ports = Ports(
        run=fake,
        clock=lambda: NOW,
        sleep=lambda s: None,
        host=lambda: "host-a",
        environ={"PATH": "/usr/bin:/bin"},
    )
    with ContainerManager(resolved, ports) as mgr:
        mgr.cleanup("light")

    removed = [argv[-1] for argv in fake.matching(lambda argv: argv[3:4] == ["rmi"])]
    assert removed == ["orphan/unwanted:1"]


def test_offline_prepare_images_skips_remote_pull(tmp_path, monkeypatch):
    """D-13: offline mode and offline-unverified build skip compose pull instead of failing."""
    manager, fake = make_manager(tmp_path, None, {"search-rag": {"enabled": True}})
    fake.respond = responder(manager.resolved.data_root, images=True)
    BuildRecordStore(manager.resolved.build_record_dir).write(
        "search-rag", BuildRecord(fingerprint=FP, image_ids=[IMAGE_ID], built_at=NOW - DAY)
    )
    fixed_fingerprint(monkeypatch, digest=None)  # Simulates unverified_offline fingerprint.
    stack = manager.resolved.stack("search-rag")
    with manager:
        steps = manager.prepare_images(stack)
    assert steps[0].status == "warning"
    assert steps[1].status == "skipped" and "offline" in steps[1].detail
    assert not fake.matching(lambda argv: is_compose(argv, "pull"))

    # Explicit offline=True skips pull_images directly even for pull-policy stacks.
    offline_mgr, offline_fake = make_manager(tmp_path, None, {"aistudio2api": {"enabled": True, "policy": "pull"}})
    offline_mgr.offline = True
    with offline_mgr:
        pull_steps = offline_mgr.prepare_images(offline_mgr.resolved.stack("aistudio2api"))
    assert pull_steps[0].status == "skipped" and pull_steps[0].detail == "offline mode"
    assert not offline_fake.matching(lambda argv: is_compose(argv, "pull"))


def test_replace_reports_ok_for_unchanged_deploy_hook_and_changed_for_completed(tmp_path):
    """Deploy hooks reporting deployment_result phase=unchanged produce status='ok'; completed produces 'changed'."""
    responses = iter([
        b'{"event": "deployment_unchanged"}\n{"event": "deployment_result", "phase": "unchanged"}\n',
        b'{"event": "deployment_phase", "phase": "completed"}\n{"event": "deployment_result", "phase": "completed"}\n',
    ])

    def respond(argv):
        if argv[:2] == [HOOK, "drain-update"]:
            return next(responses)
        return base(argv)

    manager, fake = make_manager(tmp_path, None, GATEWAY)
    base = responder(manager.resolved.data_root)
    fake.respond = respond
    stack = manager.resolved.stack("gateway")
    with manager:
        unchanged = manager.replace(stack)
        completed = manager.replace(stack)
    assert unchanged.name == "replace:gateway" and unchanged.status == "ok"
    assert completed.name == "replace:gateway" and completed.status == "changed"


def test_deploy_control_status_never_calls_ensure_daemon_or_starts_orbstack(tmp_path, monkeypatch):
    """Negative safety test: deploy_control('status') is pure read-only and must never call ensure_daemon."""
    manager, fake = make_manager(tmp_path, None, GATEWAY)
    fake.respond = lambda argv: b'{"phase":"idle"}\n' if argv[:2] == [HOOK, "status"] else result(argv, code=1)

    def forbidden_ensure_daemon(self):
        raise AssertionError("deploy_control('status') must never call ensure_daemon")

    monkeypatch.setattr(ContainerManager, "ensure_daemon", forbidden_ensure_daemon)
    monkeypatch.setattr(
        manager._chooser,
        "select",
        lambda: (_ for _ in ()).throw(AssertionError("deploy_control('status') must not select credentials")),
    )
    with manager:
        step = manager.deploy_control("status", "gateway")
    assert step.name == "deploy-status:gateway" and step.status == "ok"
    assert not fake.matching(lambda argv: argv[0] in ("open", "orbctl"))
    assert fake.matching(lambda argv: argv[:2] == [HOOK, "status"])


def test_project_file_dry_run_never_calls_ensure_local_for_normal_or_dataless_source(tmp_path, monkeypatch):
    """Negative safety test: dry-run file projection must never hydrate iCloud placeholders via ensure_local."""
    import mpcontainers.projection as proj_mod
    from mpcore.fs import PassiveStat
    from mpcontainers.specs import FileProjection

    src = tmp_path / "source.yml"
    src.write_text("key: value\n", encoding="utf-8")
    data_root = tmp_path / "data"

    def forbidden_ensure_local(path, *args, **kwargs):
        raise AssertionError(f"dry_run project_file must never call ensure_local({path})")

    monkeypatch.setattr(proj_mod, "ensure_local", forbidden_ensure_local)

    # 1. Normal on-disk file in dry-run must not call ensure_local and reports planned write without writing.
    outcome = proj_mod.project_file(
        FileProjection(source=str(src), target_rel="projected/settings.yml"),
        data_root,
        dry_run=True,
    )
    assert outcome == "written"
    assert not (data_root / "projected" / "settings.yml").exists()

    # 2. Dataless iCloud placeholder in dry-run must not call ensure_local or open/read the placeholder.
    monkeypatch.setattr(
        proj_mod,
        "stat_passive",
        lambda path: PassiveStat(status="dataless", size=12, mtime_ns=0, ino=1, is_dir=False, flags=0x40000000),
    )
    dataless_outcome = proj_mod.project_file(
        FileProjection(source=str(src), target_rel="projected/dataless.yml"),
        data_root,
        dry_run=True,
    )
    assert dataless_outcome == "written"
    assert not (data_root / "projected" / "dataless.yml").exists()


def test_list_inventory_read_path_never_selects_or_reads_credentials(tmp_path, monkeypatch):
    """Negative safety test: list_inventory must never invoke DockerConfigChooser.select() or keychain helpers."""
    from mpcontainers.phases import list_inventory
    import mpcontainers.phases as phases_mod

    compose_dir = tmp_path / "compose"
    compose_dir.mkdir()
    for name in ("bifrost", "gateway", "search-rag", "aistudio2api", "graphiti"):
        (compose_dir / f"{name}.compose.yaml").write_text("services: {}\n")

    profile = {
        "state_dir": str(tmp_path / "state"),
        "cache_dir": str(tmp_path / "cache"),
        "enabled_modules": ["containers"],
        "containers": {
            "compose_dir": str(compose_dir),
            "orbstack_app": str(tmp_path / "OrbStack.app"),
            "stacks": GATEWAY,
        },
    }
    fake = FakeDocker(responder(tmp_path / "state" / "containers"))
    monkeypatch.setattr(phases_mod.shutil, "which", lambda name, path=None: "/usr/bin/docker")
    monkeypatch.setattr(
        DockerConfigChooser,
        "select",
        lambda self: (_ for _ in ()).throw(AssertionError("inventory read path must never select Docker credentials")),
    )
    monkeypatch.setattr(
        DockerConfigChooser,
        "keychain_usable",
        lambda self: (_ for _ in ()).throw(AssertionError("inventory read path must never probe keychain")),
    )

    inv = list_inventory(profile, ports=Ports(run=fake, environ={"PATH": "/usr/bin:/bin"}), home=tmp_path / "home")
    assert inv["selection"]["docker/stack"] == ["gateway"]
    assert inv["pending_deletion"]["docker"] == ["retired"]
    assert not fake.matching(lambda argv: argv[0].startswith("docker-credential-"))
