"""Wave 8 C6: release state machine, worker lifecycle API, generation fencing and the release coordinator."""

from __future__ import annotations

import asyncio
import itertools
import json
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from mpcore.process import ProcessResult
from mpgateway import release as release_mod
from mpgateway.admission import RELEASE_TRANSITIONS, AdmissionBarrier, ReleaseStateMachine
from mpgateway.release import DockerControl, ReleaseConfig, ReleaseCoordinator, ReleaseError, main
from mpgateway.release_api import WorkerGenerationMiddleware, build_release_router

FRONT, WORKER = "fd", "gw"
TARGET = "http://gateway:9223"
PUBLIC = {"9223/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9223"}]}


# -- state machine -----------------------------------------------------------------------------
def test_release_machine_validates_and_persists_every_transition() -> None:
    saved: list[dict[str, Any]] = []
    machine = ReleaseStateMachine(record={"phase": "idle", "owner": "o"}, persist=saved.append)
    machine.advance("prepared", old_boot="b1")
    machine.advance("prepared", note="same-phase field update")
    with pytest.raises(RuntimeError, match="prepared to completed"):
        machine.advance("completed")
    assert [r["phase"] for r in saved] == ["prepared", "prepared"] and saved[-1]["old_boot"] == "b1"
    assert machine.record == saved[-1] == {
        "phase": "prepared", "owner": "o", "old_boot": "b1", "note": "same-phase field update",
    }
    with pytest.raises(ValueError, match="unknown phase"):
        ReleaseStateMachine(record={"phase": "nonsense"})
    legacy_record = {"phase": "verified", "owner": "o"}
    legacy = ReleaseStateMachine(RELEASE_TRANSITIONS, legacy_record, saved.append)
    assert legacy.record == legacy_record
    with pytest.raises(RuntimeError, match="verified to switching"):
        legacy.advance("switching")
    assert legacy.record == legacy_record and len(saved) == 2
    reachable = {"idle"}
    frontier = ["idle"]
    while frontier:
        for nxt in RELEASE_TRANSITIONS.get(frontier.pop(), ()):
            if nxt not in reachable:
                reachable.add(nxt)
                frontier.append(nxt)
    assert {"completed", "rolled_back", "cancelled", "verified"} <= reachable


# -- worker lifecycle API and fencing -----------------------------------------------------------
def _lifecycle_app(barrier: AdmissionBarrier, queue: dict[str, Any]) -> FastAPI:
    app = FastAPI()
    app.include_router(build_release_router(barrier, queues={"logs": lambda: queue},
                                            work={"perf_query_pool": lambda: {"pending": 0, "active": 0}}))

    @app.get("/v1/models")
    async def models() -> dict[str, Any]:
        return {"data": [{"id": "m"}]}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def _client(app: Any, host: str = "127.0.0.1") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 4000)), base_url="http://w")


def test_lifecycle_api_drains_seals_and_resumes_with_owner_and_generation_fences() -> None:
    barrier = AdmissionBarrier(worker_generation="boot-1")
    queue = {"outstanding": 0, "in_flight": 0, "counts": {"dropped": 0}}
    app = _lifecycle_app(barrier, queue)

    async def run() -> None:
        async with _client(app, "172.18.0.5") as remote:
            assert (await remote.get("/__lifecycle/status")).status_code == 403
        async with _client(app) as client:
            status = (await client.get("/__lifecycle/status")).json()
            assert status["version"] == 1 and status["boot_id"] == "boot-1" and status["state"] == "serving"
            assert status["idle"] is True and status["ready"] is False and status["accounting_intact"] is True
            post = lambda action, owner="op", boot="boot-1": client.post(f"/__lifecycle/{action}",  # noqa: E731
                                                                         json={"owner": owner, "boot": boot})
            assert (await post("drain", boot="stale")).json()["error"] == "owner_or_generation_mismatch"
            lease = barrier.try_enter("route")
            drained = (await post("drain")).json()
            assert drained["state"] == "draining" and drained["owner"] == "op" and drained["roots"] == 1
            assert (await post("drain")).json()["state"] == "draining", "drain is idempotent for its owner"
            assert (await post("drain", owner="other")).json()["error"] == "owned_by_another_update"
            assert (await post("seal")).json()["error"] == "work_still_active"
            barrier.release(lease.lease_id)
            queue["outstanding"] = 1
            assert (await post("seal")).json()["error"] == "work_still_active"
            queue["outstanding"] = 0
            ready = (await client.get("/__lifecycle/status")).json()
            assert ready["ready"] is True and ready["idle"] is True
            assert (await post("seal", owner="other")).json()["error"] == "not_draining_for_owner"
            assert (await post("seal")).json()["state"] == "sealed"
            assert (await post("resume", owner="other")).json()["error"] == "owned_by_another_update"
            resumed = (await post("resume")).json()
            assert resumed["state"] == "serving" and resumed["owner"] is None
            await post("drain")
            queue["counts"]["dropped"] = 3
            faulted = (await client.get("/__lifecycle/status")).json()
            assert faulted["drain_faults"] == ["log_records_lost"] and faulted["ready"] is False
            assert (await post("seal")).json()["error"] == "work_still_active"
            assert (await client.post("/__lifecycle/explode", json={"owner": "op", "boot": "boot-1"})).status_code == 400

    asyncio.run(run())


def test_generation_middleware_fences_frontdoor_requests() -> None:
    barrier = AdmissionBarrier(worker_generation="boot-1")
    app = WorkerGenerationMiddleware(_lifecycle_app(barrier, {"outstanding": 0, "in_flight": 0, "counts": {}}), barrier)

    async def run() -> None:
        async with _client(app) as client:
            ok = await client.get("/v1/models", headers={"X-UCP-Expected-Worker": "boot-1"})
            assert ok.status_code == 200 and ok.headers["x-ucp-worker-generation"] == "boot-1"
            stale = await client.get("/v1/models", headers={"X-UCP-Expected-Worker": "boot-0"})
            assert stale.status_code == 503 and stale.json()["error"]["code"] == "worker_generation_mismatch"
            assert stale.headers["retry-after"] == "5"
            barrier.begin_drain("op")
            assert (await client.get("/v1/models")).json()["error"]["code"] == "worker_draining"
            assert (await client.get("/v1/models", headers={"X-UCP-Expected-Worker": "boot-1"})).status_code == 200
            snap = barrier.snapshot()
            barrier.seal("op", snap.generation)
            sealed = await client.get("/v1/models", headers={"X-UCP-Expected-Worker": "boot-1"})
            assert sealed.json()["error"]["code"] == "worker_sealed"
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/__lifecycle/status")).json()["state"] == "sealed"

    asyncio.run(run())


# -- fake Docker -------------------------------------------------------------------------------
class FakeWorker:
    def __init__(self, boot: str) -> None:
        self.boot, self.state, self.owner = boot, "serving", None
        self.roots = 0
        self.dropped = 0
        self.idle_after_start = True

    def status(self) -> dict[str, Any]:
        idle = self.roots == 0 and self.idle_after_start
        return {"version": 1, "boot_id": self.boot, "role": "worker", "state": self.state, "owner": self.owner,
                "roots": self.roots, "children": 0, "resources": 0, "background": 0, "cleanup_failed": 0,
                "work_pool": {"pending": 0, "active": 0},
                "logs": {"outstanding": 0, "in_flight": 0, "counts": {"dropped": self.dropped}},
                "persistence": {"known": True, "outstanding": 0, "in_flight": 0},
                "accounting_intact": self.dropped == 0, "drain_faults": ["log_records_lost"] if self.dropped else [],
                "ready": self.state in ("draining", "sealed") and idle and not self.dropped,
                "idle": idle and not self.dropped}

    def command(self, action: str, owner: str | None, boot: str | None) -> tuple[int, dict[str, Any]]:
        if action == "status":
            return 0, self.status()
        if boot != self.boot:
            return 1, {"error": "owner_or_generation_mismatch"}
        if action == "drain" and self.state == "serving":
            self.state, self.owner = "draining", owner
        elif action == "seal":
            if self.owner != owner or not self.status()["ready"]:
                return 1, {"error": "work_still_active"}
            self.state = "sealed"
        elif action == "resume":
            if self.owner not in (None, owner):
                return 1, {"error": "owned_by_another_update"}
            self.state, self.owner = "serving", None
        return 0, self.status()


class FakeFront:
    def __init__(self, boot: str) -> None:
        self.instance, self.state, self.owner, self.boot, self.target = "inst-1", "serving" if boot else "holding", "", boot, TARGET
        self.active = 0
        self.drain_polls = 0

    def status(self) -> dict[str, Any]:
        if self.drain_polls and self.state == "holding":
            self.drain_polls -= 1
            if self.drain_polls == 0:
                self.active = 0
        return {"version": 1, "instance_id": self.instance, "state": self.state, "owner": self.owner,
                "worker_boot": self.boot, "target": self.target, "active": self.active, "queued": 0,
                "queued_bytes": 0, "stored_bytes": 0}

    def control(self, action: str, flags: dict[str, str], docker: FakeDocker) -> tuple[int, dict[str, Any]]:
        if action == "status":
            return 0, self.status()
        owner, instance, boot = flags.get("--owner", ""), flags.get("--instance", ""), flags.get("--worker-boot", "")
        conflict = (1, {"error": "state_or_owner_conflict", "status": self.status()})
        if not owner or (instance and instance != self.instance):
            return conflict
        if action != "activate" and boot and boot != self.boot:
            return conflict
        if action == "hold":
            if self.state == "switching" or (self.owner and self.owner != owner):
                return conflict
            self.state, self.owner = "holding", owner
        elif action == "switching":
            if self.state not in ("holding", "switching") or self.owner != owner or self.active:
                return conflict
            self.state = "switching"
        elif action == "activate":
            if self.state != "switching" or self.owner != owner or self.active:
                return conflict
            worker = docker.worker_for(boot)
            if worker is None or worker.state != "serving":
                return 1, {"error": "worker_generation_unverified", "status": self.status()}
            self.boot, self.target, self.state, self.owner = boot, flags["--target"], "serving", ""
        elif action == "cancel":
            if self.state != "holding" or self.owner != owner or not self.boot:
                return conflict
            self.state, self.owner = "serving", ""
        return 0, self.status()


class FakeDocker:
    """Interprets the argv issued by DockerControl against an in-memory frontdoor and worker."""

    def __init__(self, *, front_boot: str = "boot-old", worker_running: bool = True) -> None:
        self.ids = itertools.count(1)
        self.boots = itertools.count(1)
        self.images = {"macos-platform/gateway:local": "sha256:new", "macos-platform/frontdoor:local": "sha256:front"}
        self.containers: dict[str, dict[str, Any]] = {}
        self.workers: dict[str, FakeWorker] = {}
        self.front = FakeFront(front_boot)
        self.add_front()
        if worker_running:
            self.add_worker("sha256:old", "boot-old")
        self.compose_fail = False
        self.reuse_boot = False
        self.new_worker_idle = True
        self.probe_ok = True
        self.calls: list[list[str]] = []
        self.compose_files: list[str] = []
        self.after_status: Any = None

    def _row(self, name: str, image: str, **host: Any) -> dict[str, Any]:
        return {"Id": f"id-{next(self.ids)}", "Name": name, "Image": image, "State": {"Running": True},
                "HostConfig": {"PortBindings": {}, "RestartPolicy": {"Name": "unless-stopped"}, **host},
                "Config": {"Env": ["SECRET_KEY=value"], "Labels": {"com.docker.compose.config-hash": "h-old"},
                           "Cmd": ["python3", "-m", "mpgateway"]},
                "Mounts": [{"Type": "bind", "Source": "/data", "Destination": "/data", "RW": True}],
                "NetworkSettings": {"Networks": {"proj_gateway-internal": {"Aliases": ["gateway"]}}}}

    def add_front(self) -> None:
        self.containers[FRONT] = self._row(FRONT, "sha256:front", PortBindings=PUBLIC)

    def add_worker(self, image: str, boot: str) -> None:
        self.containers[WORKER] = self._row(WORKER, image)
        self.workers[WORKER] = FakeWorker(boot)

    def worker_for(self, boot: str) -> FakeWorker | None:
        worker = self.workers.get(WORKER)
        running = self.containers.get(WORKER, {}).get("State", {}).get("Running")
        return worker if worker is not None and worker.boot == boot and running else None

    def _ok(self, payload: Any, code: int = 0) -> ProcessResult:
        out = payload if isinstance(payload, str) else json.dumps(payload)
        return ProcessResult(argv=["docker"], returncode=code, stdout=out.encode(), stderr=b"", timed_out=False,
                             duration_ms=0.0)

    def config(self) -> dict[str, Any]:
        return {"name": "proj", "services": {
            "gateway": {"image": "macos-platform/gateway:local", "build": {"context": "."}, "expose": ["9223"]},
            "frontdoor": {"image": "macos-platform/frontdoor:local", "ports": [{"published": "9223"}]}}}

    def __call__(self, argv: Sequence[str], timeout: float) -> ProcessResult:
        args = list(argv)
        assert args[0] == "docker" and timeout > 0
        if args[1] == "--context":
            args = args[3:]
        else:
            args = args[1:]
        self.calls.append(args)
        if args[:2] == ["context", "show"]:
            return self._ok("orbstack\n")
        if args[:2] == ["ps", "-a"]:
            return self._ok("\n".join(self.containers))
        if args[0] == "inspect":
            return self._ok([self.containers[args[1]]])
        if args[:2] == ["image", "inspect"]:
            return self._ok([{"Id": self.images[args[2]]}])
        if args[0] == "exec" and args[1] == FRONT:
            index = args.index("ctl")
            action, rest = args[index + 1], args[index + 2:]
            code, body = self.front.control(action, dict(zip(rest[::2], rest[1::2])), self)
            if self.after_status is not None and action == "status":
                self.after_status()
            return self._ok(body, code)
        if args[0] == "exec" and args[1] in self.containers and (
            "probe" in args or (len(args) >= 5 and args[2:4] == ["python3", "-c"] and "urllib.request" in args[4])
        ):
            if args[1] == WORKER:
                return self._ok("1", 0 if self.probe_ok else 1)
            # Legacy incumbent containers do NOT have mpgateway installed; reject any mpgateway import!
            if any("mpgateway" in token for token in args[2:]):
                return self._ok("ModuleNotFoundError: No module named 'mpgateway'", 1)
            return self._ok("1", 0 if getattr(self, "incumbent_probe_ok", True) else 1)
        if args[0] == "exec" and args[1] in self.workers:
            index = args.index("lifecycle")
            action, rest = args[index + 1], dict(zip(args[index + 2::2], args[index + 3::2]))
            code, body = self.workers[args[1]].command(action, rest.get("--owner"), rest.get("--boot"))
            return self._ok(body, code)
        if args[0] == "compose" and "config" in args:
            if "--hash" in args:
                return self._ok("h-target\n")
            return self._ok(self.config())
        if args[0] == "compose" and "up" in args:
            file = args[args.index("-f") + 1]
            self.compose_files.append(Path(file).name)
            service = args[-1]
            if self.compose_fail and Path(file).name == "target.json":
                return self._ok("", 1)
            spec = json.loads(Path(file).read_text())["services"][service]
            if service == "frontdoor":
                self.add_front()
                self.front = FakeFront("")
                return self._ok("")
            boot = "boot-old" if self.reuse_boot else f"boot-{next(self.boots)}"
            self.add_worker(spec["image"], boot)
            self.workers[WORKER].idle_after_start = self.new_worker_idle or Path(file).name != "target.json"
            return self._ok("")
        if args[0] == "update":
            self.containers[args[-1]]["HostConfig"]["RestartPolicy"]["Name"] = args[1].split("=", 1)[1]
            return self._ok("")
        if args[0] == "stop":
            self.containers[args[-1]]["State"]["Running"] = False
            return self._ok("")
        if args[0] == "start":
            self.containers[args[-1]]["State"]["Running"] = True
            return self._ok("")
        if args[:2] == ["rm", "-f"]:
            self.containers.pop(args[2], None)
            self.workers.pop(args[2], None)
            return self._ok("")
        raise AssertionError(f"unexpected docker argv {args}")


def _coordinator(tmp_path: Path, docker: FakeDocker, **overrides: Any) -> ReleaseCoordinator:
    settings: dict[str, Any] = {"poll_s": 0.0, "readiness_timeout_s": 2.0, **overrides}
    config = ReleaseConfig(state_dir=tmp_path / "state", compose_args=("-p", "proj", "-f", "stack.yaml"),
                           frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET, **settings)
    events: list[tuple[str, dict[str, Any]]] = []
    return ReleaseCoordinator(config, docker=DockerControl(config, runner=docker), sleep=lambda _: None,
                              emit=lambda event, **fields: events.append((event, fields)))


def _phases(tmp_path: Path) -> str:
    return json.loads((tmp_path / "state" / "transaction.json").read_text())["phase"]


def test_continue_release_accepts_a_persisted_verified_record_without_docker(tmp_path: Path) -> None:
    docker = FakeDocker()
    coordinator = _coordinator(tmp_path, docker)
    path = tmp_path / "state" / "transaction.json"
    path.parent.mkdir()
    legacy = '{"phase":"verified","owner":"old-operator"}\n'
    path.write_text(legacy)
    assert coordinator.continue_release() == "verified"
    assert path.read_text() == legacy and not docker.calls


def test_drain_update_holds_drains_replaces_and_activates_the_new_generation(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.front.drain_polls = 2
    coordinator = _coordinator(tmp_path, docker)
    seen: list[str] = []
    original = coordinator._phase
    coordinator._phase = lambda phase, **fields: (seen.append(phase), original(phase, **fields))[1]  # type: ignore[method-assign]
    docker.front.active = 1
    assert coordinator.drain_update() == "completed"
    assert seen == ["prepared", "holding", "draining", "sealed", "switching", "replacing", "starting", "activating",
                    "completed"]
    assert docker.front.state == "serving" and docker.front.boot == "boot-1" and docker.front.owner == ""
    assert docker.containers[WORKER]["Image"] == "sha256:new" and docker.workers[WORKER].state == "serving"
    state_dir = tmp_path / "state"
    assert not (state_dir / "target.json").exists() and not (state_dir / "rollback.json").exists()
    receipt = json.loads((state_dir / "receipt.json").read_text())
    assert receipt["image"] == "sha256:new" and receipt["container"] == docker.containers[WORKER]["Id"]
    assert stat.S_IMODE((state_dir / "transaction.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert docker.compose_files == ["target.json"]
    up = next(call for call in docker.calls if call[0] == "compose" and "up" in call)
    assert up[-8:] == ["up", "-d", "--no-build", "--pull", "never", "--no-deps", "--force-recreate", "gateway"]
    # A second run with the receipt in place is a no-op that never holds the frontdoor.
    calls = len(docker.calls)
    assert _coordinator(tmp_path, docker).drain_update() == "unchanged"
    assert not any(call[0] == "exec" and "hold" in call for call in docker.calls[calls:])


def test_unready_new_generation_rolls_back_to_the_previous_image(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.reuse_boot = True
    coordinator = _coordinator(tmp_path, docker)
    with pytest.raises(ReleaseError, match="new_worker_unready_rolled_back"):
        coordinator.drain_update()
    assert _phases(tmp_path) == "rolled_back"
    assert docker.compose_files == ["target.json", "rollback.json"]
    assert docker.containers[WORKER]["Image"] == "sha256:old"
    assert docker.front.state == "serving" and docker.front.boot == docker.workers[WORKER].boot
    rollback_env = docker.containers[WORKER]
    assert rollback_env["Image"] == "sha256:old"


def test_compose_failure_rolls_back_and_mutation_without_rollback_is_caught(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    docker = FakeDocker()
    docker.compose_fail = True
    with pytest.raises(ReleaseError, match="new_worker_start_failed_rolled_back"):
        _coordinator(tmp_path / "a", docker).drain_update()
    assert json.loads((tmp_path / "a" / "state" / "transaction.json").read_text())["phase"] == "rolled_back"
    assert docker.front.state == "serving"
    # Mutation control: without the rollback step the frontdoor would stay switched to nothing.
    broken = FakeDocker()
    broken.compose_fail = True
    monkeypatch.setattr(ReleaseCoordinator, "_rollback", lambda self: "rolled_back")
    with pytest.raises(ReleaseError):
        _coordinator(tmp_path / "b", broken).drain_update()
    assert broken.front.state == "switching", "the rollback assertion above must depend on the real rollback"


def test_fencing_rejects_a_swapped_frontdoor_and_a_restarted_worker(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    docker = FakeDocker()
    docker.front.active = 1
    docker.front.drain_polls = 5

    def swap_instance() -> None:
        if docker.front.state == "holding":
            docker.front.instance = "inst-2"

    docker.after_status = swap_instance
    with pytest.raises(ReleaseError, match="frontdoor_instance_changed"):
        _coordinator(tmp_path / "a", docker).drain_update()
    assert docker.workers[WORKER].state == "serving", "no drain against an unverified frontdoor"
    restarted = FakeDocker()
    restarted.front.active = 1
    restarted.front.drain_polls = 5

    def restart_worker() -> None:
        if restarted.front.state == "holding":
            restarted.workers[WORKER].boot = "boot-restarted"

    restarted.after_status = restart_worker
    with pytest.raises(ReleaseError, match="worker_boot_changed"):
        _coordinator(tmp_path / "b", restarted).drain_update()
    # Mutation control: bypassing the instance fence lets the release continue against the swapped door.
    mutated = FakeDocker()
    mutated.front.active = 1
    mutated.front.drain_polls = 2
    mutated.after_status = lambda: setattr(mutated.front, "instance", "inst-2") if mutated.front.state == "holding" else None
    monkeypatch.setattr(ReleaseCoordinator, "_current",
                        lambda self, *, old_worker=True: release_mod.protocol(self.docker.front("status"), "instance_id"))
    with pytest.raises(ReleaseError) as caught:
        _coordinator(tmp_path / "c", mutated).drain_update()
    assert "instance" not in str(caught.value), "the fence test must fail when the fence is removed"


def test_cancel_before_replacement_resumes_old_worker_and_refuses_after_switch(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.front.active = 1
    docker.front.drain_polls = 10 ** 6
    coordinator = _coordinator(tmp_path, docker, readiness_timeout_s=0.01)

    def stop_after_hold(self: ReleaseCoordinator, _poll: float) -> None:
        raise release_mod.ObservationStopped()

    coordinator._sleep = lambda _: stop_after_hold(coordinator, _)
    with pytest.raises(release_mod.ObservationStopped):
        coordinator.drain_update()
    # D-11: interruption before replacement releases the frontdoor hold and resumes serving.
    assert _phases(tmp_path) == "cancelled"
    assert docker.front.state == "serving" and docker.front.owner == ""
    assert docker.workers[WORKER].state == "serving"

    # Explicit cancel() on a persisted holding transaction also resumes serving, and refuses after switch.
    record = json.loads((tmp_path / "state" / "transaction.json").read_text())
    record["phase"] = "holding"
    (tmp_path / "state" / "transaction.json").write_text(json.dumps(record))
    docker.front.state = "holding"
    docker.front.owner = record["owner"]
    assert _coordinator(tmp_path, docker).cancel() == "cancelled"
    assert docker.front.state == "serving" and docker.front.owner == "" and docker.workers[WORKER].state == "serving"
    record["phase"] = "replacing"
    (tmp_path / "state" / "transaction.json").write_text(json.dumps(record))
    with pytest.raises(ReleaseError, match="cancel_only_before_replacement"):
        _coordinator(tmp_path, docker).cancel()


def test_drain_fault_observer_lock_and_pending_guards(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.workers[WORKER].dropped = 0
    coordinator = _coordinator(tmp_path, docker)
    original = docker.workers[WORKER].command

    def lossy(action: str, owner: str | None, boot: str | None) -> tuple[int, dict[str, Any]]:
        result = original(action, owner, boot)
        if action == "drain":
            docker.workers[WORKER].dropped = 2
        return result

    docker.workers[WORKER].command = lossy  # type: ignore[method-assign]
    with pytest.raises(ReleaseError, match="drain_failed:log_records_lost"):
        coordinator.drain_update()
    assert _phases(tmp_path) == "drain_failed"
    with pytest.raises(ReleaseError, match="transaction_pending_use_continue"):
        _coordinator(tmp_path, docker).drain_update()
    with coordinator.lock():
        with pytest.raises(ReleaseError, match="another_deployment_observer_is_running"):
            _coordinator(tmp_path, docker).cancel()
    assert _coordinator(tmp_path, docker).cancel() == "cancelled"


def test_explicit_rollback_after_replacement_started(tmp_path: Path) -> None:
    docker = FakeDocker()
    docker.new_worker_idle = False
    coordinator = _coordinator(tmp_path, docker, readiness_timeout_s=0.0)
    with pytest.raises(ReleaseError):
        coordinator.drain_update()
    with pytest.raises(ReleaseError, match="rollback_only_after_replacement_started"):
        _coordinator(tmp_path / "other", FakeDocker()).rollback()
    assert _phases(tmp_path) == "rollback_starting", "an unready rollback keeps admission held"
    assert docker.front.state == "switching"
    with pytest.raises(ReleaseError, match="transaction_pending_use_continue"):
        _coordinator(tmp_path, docker).drain_update()
    assert _coordinator(tmp_path, docker).rollback() == "rolled_back"
    assert docker.containers[WORKER]["Image"] == "sha256:old" and docker.front.state == "serving"
    assert docker.front.boot == docker.workers[WORKER].boot
    assert _coordinator(tmp_path, docker).continue_release() == "rolled_back"


def test_bootstrap_moves_the_public_port_and_rolls_back_on_failure(tmp_path: Path) -> None:
    docker = FakeDocker(front_boot="")
    docker.containers.pop(FRONT)
    docker.containers.pop(WORKER)
    docker.workers.clear()
    docker.containers["legacy"] = docker._row("legacy", "sha256:legacy", PortBindings=PUBLIC)
    assert _coordinator(tmp_path / "ok", docker).bootstrap("legacy") == "completed"
    assert docker.containers["legacy"]["State"]["Running"] is False
    assert docker.containers["legacy"]["HostConfig"]["RestartPolicy"]["Name"] == "no"
    assert docker.front.state == "serving" and docker.front.boot == docker.workers[WORKER].boot
    assert not (tmp_path / "ok" / "state" / "bootstrap" / "stack.json").exists()
    failing = FakeDocker(front_boot="")
    failing.containers.pop(FRONT)
    failing.containers.pop(WORKER)
    failing.workers.clear()
    failing.containers["legacy"] = failing._row("legacy", "sha256:legacy", PortBindings=PUBLIC)
    failing.probe_ok = False
    with pytest.raises(ReleaseError):
        _coordinator(tmp_path / "bad", failing).bootstrap("legacy")
    assert failing.containers["legacy"]["State"]["Running"] is True
    assert failing.containers["legacy"]["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped"
    assert FRONT not in failing.containers and WORKER not in failing.containers
    state = json.loads((tmp_path / "bad" / "state" / "bootstrap" / "state.json").read_text())
    assert state["phase"] == "rolled_back"
    with pytest.raises(ReleaseError, match="bootstrap_state_exists"):
        _coordinator(tmp_path / "bad", failing).bootstrap("legacy")


def test_bootstrap_fresh_starts_frontdoor_and_worker_and_rolls_back_without_incumbent(tmp_path: Path) -> None:
    docker = FakeDocker(front_boot="")
    docker.containers.pop(FRONT)
    docker.containers.pop(WORKER)
    docker.workers.clear()
    coordinator = _coordinator(tmp_path / "ok", docker)
    with pytest.raises(ReleaseError, match="bootstrap_requires_incumbent_or_fresh"):
        coordinator.bootstrap()
    with pytest.raises(ReleaseError, match="bootstrap_fresh_and_incumbent_mutually_exclusive"):
        coordinator.bootstrap("legacy", fresh=True)
    assert coordinator.bootstrap(fresh=True) == "completed"
    assert docker.front.state == "serving" and docker.front.boot == docker.workers[WORKER].boot
    assert not any(call[0] in ("stop", "update") for call in docker.calls)
    assert not (tmp_path / "ok" / "state" / "bootstrap" / "stack.json").exists()
    ok_state = json.loads((tmp_path / "ok" / "state" / "bootstrap" / "state.json").read_text())
    assert ok_state["phase"] == "completed" and ok_state["fresh"] is True and ok_state["incumbent"] is None

    # Fresh bootstrap rollback removes newly created containers without expecting an incumbent.
    failing = FakeDocker(front_boot="")
    failing.containers.pop(FRONT)
    failing.containers.pop(WORKER)
    failing.workers.clear()
    failing.probe_ok = False
    with pytest.raises(ReleaseError):
        _coordinator(tmp_path / "bad", failing).bootstrap(fresh=True)
    assert FRONT not in failing.containers and WORKER not in failing.containers
    bad_state = json.loads((tmp_path / "bad" / "state" / "bootstrap" / "state.json").read_text())
    assert bad_state["phase"] == "rolled_back" and bad_state["fresh"] is True

    # CLI parser requires exactly one of --incumbent or --fresh.
    parsed = release_mod._parser().parse_args(["bootstrap", "--state-dir", str(tmp_path), "--fresh"])
    assert parsed.fresh is True and parsed.incumbent is None
    with pytest.raises(SystemExit) as missing_exc:
        release_mod._parser().parse_args(["bootstrap", "--state-dir", str(tmp_path)])
    assert missing_exc.value.code == 2
    with pytest.raises(SystemExit) as both_exc:
        release_mod._parser().parse_args(
            ["bootstrap", "--state-dir", str(tmp_path), "--fresh", "--incumbent", "legacy"]
        )
    assert both_exc.value.code == 2


def test_recover_start_waits_for_frontdoor_and_worker_readiness(tmp_path: Path) -> None:
    docker = FakeDocker(front_boot="")
    front_boot_polls = {"remaining": 2}
    worker_boot_polls = {"remaining": 2}

    def flaky_start_runner(argv: Sequence[str], timeout: float) -> ProcessResult:
        args = list(argv)
        if args[0] == "docker" and "compose" in args and "up" in args and "--no-recreate" in args:
            return ProcessResult(argv=args, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)
        if args[0] == "docker" and "exec" in args and FRONT in args and "status" in args:
            if front_boot_polls["remaining"] > 0:
                front_boot_polls["remaining"] -= 1
                return ProcessResult(
                    argv=args, returncode=1, stdout=b"", stderr=b"control socket not ready",
                    timed_out=False, duration_ms=0.0,
                )
        if args[0] == "docker" and "exec" in args and WORKER in args and "status" in args:
            if worker_boot_polls["remaining"] > 0:
                worker_boot_polls["remaining"] -= 1
                return ProcessResult(
                    argv=args, returncode=1, stdout=b"", stderr=b"uvicorn starting",
                    timed_out=False, duration_ms=0.0,
                )
        return docker(argv, timeout)

    config = ReleaseConfig(
        state_dir=tmp_path / "state", compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET,
        poll_s=0.0, readiness_timeout_s=2.0,
    )
    coordinator = ReleaseCoordinator(config, docker=DockerControl(config, runner=flaky_start_runner), sleep=lambda _: None)
    assert coordinator.recover(start=True) == "completed"
    assert front_boot_polls["remaining"] == 0 and worker_boot_polls["remaining"] == 0
    assert docker.front.state == "serving" and docker.front.boot == "boot-old"

    # Security violation (published worker) must fail immediately during recover(start=True), not wait out timeout.
    pub_docker = FakeDocker(front_boot="")
    pub_docker.containers[WORKER]["HostConfig"]["PortBindings"] = PUBLIC

    def pub_runner(argv: Sequence[str], timeout: float) -> ProcessResult:
        args = list(argv)
        if args[0] == "docker" and "compose" in args and "up" in args and "--no-recreate" in args:
            return ProcessResult(argv=args, returncode=0, stdout=b"", stderr=b"", timed_out=False, duration_ms=0.0)
        return pub_docker(argv, timeout)

    pub_cfg = ReleaseConfig(
        state_dir=tmp_path / "pub-state", compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET,
        poll_s=0.0, readiness_timeout_s=2.0,
    )
    with pytest.raises(ReleaseError, match="worker_must_be_private"):
        ReleaseCoordinator(pub_cfg, docker=DockerControl(pub_cfg, runner=pub_runner), sleep=lambda _: None).recover(start=True)


def test_recover_binds_a_cold_holding_frontdoor_to_the_running_worker(tmp_path: Path) -> None:
    docker = FakeDocker(front_boot="")
    assert _coordinator(tmp_path, docker).recover() == "completed"
    assert docker.front.state == "serving" and docker.front.boot == "boot-old"
    assert _coordinator(tmp_path, docker).recover() == "already_serving"
    stale = FakeDocker()
    stale.workers[WORKER].boot = "boot-restarted"
    assert _coordinator(tmp_path / "stale", stale).recover() == "completed"
    assert stale.front.boot == "boot-restarted"
    unknown = FakeDocker()
    unknown.front.state = "holding"
    with pytest.raises(ReleaseError, match="held_frontdoor_has_unknown_generation"):
        _coordinator(tmp_path / "unknown", unknown).recover()


def test_recovery_activation_checks_switch_and_persists_intent_before_control(tmp_path: Path) -> None:
    class RacingDocker(FakeDocker):
        def __call__(self, args: Sequence[str], timeout: float) -> ProcessResult:
            if "activate" in args:
                assert json.loads(coordinator.recovery_path.read_text())["phase"] == "activating"
            result = super().__call__(args, timeout)
            if "switching" in args and self.front.state == "switching":
                self.front.owner = "another-observer"
            return result

    docker = RacingDocker(front_boot="")
    coordinator = _coordinator(tmp_path, docker)
    with pytest.raises(ReleaseError, match="^frontdoor_switch_not_confirmed$"):
        coordinator.recover()
    saved = json.loads(coordinator.recovery_path.read_text())
    assert saved["phase"] == "switching" and not any("activate" in call for call in docker.calls)

    docker.front.owner = saved["owner"]
    assert coordinator.continue_release() == "completed"
    assert docker.front.state == "serving" and docker.front.boot == "boot-old"


def test_cli_requires_compose_arguments_and_reports_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["drain-update", "--state-dir", str(tmp_path)]) == 2
    assert main(["status", "--state-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(out) == {"event": "deployment_status", "release": None, "bootstrap": None, "recovery": None}


def test_cli_lifecycle_and_probe_against_a_local_worker(monkeypatch: pytest.MonkeyPatch,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    barrier = AdmissionBarrier(worker_generation="boot-9")
    app = _lifecycle_app(barrier, {"outstanding": 0, "in_flight": 0, "counts": {}})
    class LocalClient(httpx.Client):
        def __init__(self, **kwargs: Any) -> None:
            kwargs.pop("trust_env", None)
            super().__init__(transport=_SyncASGI(app), **kwargs)

    monkeypatch.setattr(release_mod.httpx, "Client", LocalClient)
    assert main(["lifecycle", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["boot_id"] == "boot-9"
    assert main(["lifecycle", "drain", "--owner", "op", "--boot", "wrong"]) == 1
    assert main(["probe"]) == 0 and capsys.readouterr().out.strip().endswith("1")


class _SyncASGI(httpx.BaseTransport):
    """Run an ASGI app for the synchronous CLI client, presenting a loopback peer."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def call() -> httpx.Response:
            transport = httpx.ASGITransport(app=self._app, client=("127.0.0.1", 5000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                reply = await client.request(request.method, str(request.url), content=request.content,
                                             headers=request.headers)
                return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        return asyncio.run(call())


def test_rollback_snapshot_reproduces_container_and_refuses_published_workers() -> None:
    docker = FakeDocker()
    old = docker.containers[WORKER]
    snapshot = release_mod.rollback_compose(old, "proj", "gateway", WORKER)
    spec = snapshot["services"]["gateway"]
    assert spec["image"] == "sha256:old" and spec["container_name"] == WORKER and spec["restart"] == "unless-stopped"
    assert spec["volumes"] == [{"type": "bind", "source": "/data", "target": "/data", "read_only": False}]
    assert snapshot["networks"] == {"saved_network_0": {"external": True, "name": "proj_gateway-internal"}}
    published = json.loads(json.dumps(old))
    published["HostConfig"]["PortBindings"] = PUBLIC
    with pytest.raises(ReleaseError, match="published_worker_requires_bootstrap"):
        release_mod.rollback_compose(published, "proj", "gateway", WORKER)


def test_release_config_defaults_match_gateway_compose_and_auto_detect_container_names(tmp_path: Path) -> None:
    import yaml

    compose_path = Path(__file__).resolve().parents[3] / "packages" / "containers" / "compose" / "gateway.compose.yaml"
    doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    front_name = doc["services"]["frontdoor"]["container_name"].split(":-", 1)[1].rstrip("}")
    worker_name = doc["services"]["gateway"]["container_name"].split(":-", 1)[1].rstrip("}")

    cfg = ReleaseConfig(state_dir=tmp_path / "state", compose_args=())
    assert cfg.frontdoor_container == front_name == "mactrl-frontdoor"
    assert cfg.worker_container == worker_name == "mactrl-gateway"


def test_sm03_release_status_creates_no_state_dir_when_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "never-created" / "release-state"
    assert not missing.exists() and not missing.parent.exists()

    cfg = ReleaseConfig(state_dir=missing, compose_args=())
    coordinator = ReleaseCoordinator(cfg)
    assert coordinator.status() == {"release": None, "bootstrap": None, "recovery": None}
    assert not missing.exists() and not missing.parent.exists()

    assert main(["status", "--state-dir", str(missing)]) == 0
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(out) == {"event": "deployment_status", "release": None, "bootstrap": None, "recovery": None}
    assert not missing.exists() and not missing.parent.exists()

    # Locking or writing lazily creates the state directory with 0700 mode.
    with coordinator.lock():
        assert missing.is_dir()
        assert stat.S_IMODE(missing.stat().st_mode) == 0o700


    # When CLI omits container flags and compose config specifies custom container_name values, auto-detect them.
    custom_cfg = ReleaseConfig(state_dir=tmp_path / "state", compose_args=("-f", "gateway.compose.yaml"))
    payload = json.dumps({
        "name": "mactrl-gateway",
        "services": {
            "frontdoor": {"container_name": "custom-frontdoor"},
            "gateway": {"container_name": "custom-gateway"},
        },
    }).encode()
    ctrl = DockerControl(
        custom_cfg,
        runner=lambda argv, timeout: ProcessResult(argv=list(argv), returncode=0, stdout=payload, stderr=b"",
                                                   timed_out=False, duration_ms=0.0),
    )
    resolved = release_mod._resolve_container_names(
        custom_cfg, frontdoor_explicit=None, worker_explicit=None, docker=ctrl
    )
    assert resolved.frontdoor_container == "custom-frontdoor"
    assert resolved.worker_container == "custom-gateway"

    # Explicit CLI overrides win over compose container_name.
    explicit = release_mod._resolve_container_names(
        custom_cfg, frontdoor_explicit="override-fd", worker_explicit=None, docker=ctrl
    )
    assert explicit.frontdoor_container == "override-fd"
    assert explicit.worker_container == "custom-gateway"


def test_drain_timeout_cancels_and_releases_frontdoor_and_orphan_recover_clears_dead_owner(tmp_path: Path) -> None:
    """D-11: drain timeout releases frontdoor hold/owner; recover(release_orphan=True) clears a dead observer's hold."""
    docker = FakeDocker()
    docker.front.active = 2
    docker.front.drain_polls = 10 ** 6
    now = [0.0]

    def tick(_seconds: float) -> None:
        now[0] += 5.0

    config = ReleaseConfig(
        state_dir=tmp_path / "timeout-state",
        compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT,
        worker_container=WORKER,
        worker_target=TARGET,
        poll_s=1.0,
        drain_timeout_s=10.0,
    )
    coord = ReleaseCoordinator(
        config, docker=DockerControl(config, runner=docker), sleep=tick, clock=lambda: now[0]
    )
    with pytest.raises(ReleaseError, match="drain_timeout"):
        coord.drain_update()
    assert docker.front.state == "serving" and docker.front.owner == ""
    assert json.loads((tmp_path / "timeout-state" / "transaction.json").read_text())["phase"] == "cancelled"

    # Orphaned hold (e.g. SIGKILLed observer left holding + non-blank owner in transaction.json).
    orphan_docker = FakeDocker()
    orphan_dir = tmp_path / "orphan-state"
    orphan_dir.mkdir(parents=True)
    owner = "dead-observer-owner"
    orphan_docker.front.state = "holding"
    orphan_docker.front.owner = owner
    (orphan_dir / "transaction.json").write_text(json.dumps({
        "version": 1, "owner": owner, "phase": "holding", "observer_pid": 999999,
        "old_container": orphan_docker.containers[WORKER]["Id"],
        "old_image": orphan_docker.containers[WORKER]["Image"],
        "old_boot": "boot-old",
        "front_container": orphan_docker.containers[FRONT]["Id"],
        "front_instance": orphan_docker.front.instance,
        "target_image": "sha256:new", "config_hash": "h", "project": "proj",
        "docker_context": "orbstack",
    }))
    orphan_cfg = ReleaseConfig(
        state_dir=orphan_dir, compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET, poll_s=0.0,
    )
    orphan_coord = ReleaseCoordinator(orphan_cfg, docker=DockerControl(orphan_cfg, runner=orphan_docker), sleep=lambda _: None)
    with pytest.raises(ReleaseError, match="deployment_pending_use_continue"):
        orphan_coord.recover()
    assert orphan_coord.recover(release_orphan=True) == "already_serving"
    assert orphan_docker.front.state == "serving" and orphan_docker.front.owner == ""


def test_release_pins_docker_context_hashes_full_compose_and_probes_incumbent_on_rollback(tmp_path: Path) -> None:
    """G-43: pin docker context show, hash full compose config (incl. networks), and probe incumbent /v1/models on rollback."""
    docker = FakeDocker()
    networks_version = {"v": "net-1"}
    orig_config = docker.config

    def config_with_networks() -> dict[str, Any]:
        base = orig_config()
        base["networks"] = {"gw": {"driver": "bridge", "labels": {"rev": networks_version["v"]}}}
        return base

    docker.config = config_with_networks  # type: ignore[method-assign]
    assert _coordinator(tmp_path / "ctx", docker).drain_update() == "completed"
    tx = json.loads((tmp_path / "ctx" / "state" / "transaction.json").read_text())
    assert tx["docker_context"] == "orbstack"
    assert ["context", "show"] in docker.calls

    # Changing only top-level networks invalidates the cached receipt config_hash (full compose dict hash).
    first_receipt = json.loads((tmp_path / "ctx" / "state" / "receipt.json").read_text())
    networks_version["v"] = "net-2"
    assert _coordinator(tmp_path / "ctx", docker).drain_update() == "completed"
    second_receipt = json.loads((tmp_path / "ctx" / "state" / "receipt.json").read_text())
    assert second_receipt["config"] != first_receipt["config"]

    # Bootstrap rollback runs self-contained urllib /v1/models probe (NOT mpgateway.release) against the legacy incumbent.
    failing = FakeDocker(front_boot="")
    failing.containers.pop(FRONT)
    failing.containers.pop(WORKER)
    failing.workers.clear()
    failing.containers["legacy"] = failing._row("legacy", "sha256:legacy", PortBindings=PUBLIC)
    failing.probe_ok = False
    with pytest.raises(ReleaseError):
        _coordinator(tmp_path / "rb", failing).bootstrap("legacy")
    incumbent_probes = [call for call in failing.calls if call[:2] == ["exec", "legacy"] and call[2:4] == ["python3", "-c"]]
    assert incumbent_probes, f"expected self-contained python3 -c probe against legacy incumbent; calls={failing.calls}"
    assert "urllib.request" in incumbent_probes[0][4] and "mpgateway" not in incumbent_probes[0][4]
    assert incumbent_probes[0][5] == "9223"

    # _recover_locked pins docker context via _resolve_context() (not self.docker.context or "").
    rec_docker = FakeDocker(front_boot="")
    rec_coord = _coordinator(tmp_path / "rec", rec_docker)
    assert rec_coord.recover() == "completed"
    rec_state = json.loads((tmp_path / "rec" / "state" / "recovery.json").read_text())
    assert rec_state["docker_context"] == "orbstack"

    # P1-25: CLI parser prog name is ucp-release (not stale macos-platform-gateway-release).
    assert release_mod._parser().prog == "ucp-release"


def test_bootstrap_writes_receipt_and_immediate_drain_update_is_noop(tmp_path: Path) -> None:
    """bootstrap (--fresh and --incumbent) records receipt.json so immediate drain-update is unchanged with zero holds."""
    # 1. --fresh bootstrap -> immediate drain-update is unchanged.
    docker = FakeDocker(front_boot="")
    docker.containers.pop(FRONT)
    docker.containers.pop(WORKER)
    docker.workers.clear()
    assert _coordinator(tmp_path / "fresh", docker).bootstrap(fresh=True) == "completed"
    receipt_path = tmp_path / "fresh" / "state" / "receipt.json"
    assert receipt_path.is_file()
    assert stat.S_IMODE(receipt_path.stat().st_mode) == 0o600
    receipt = json.loads(receipt_path.read_text())
    assert receipt["container"] == docker.containers[WORKER]["Id"]
    assert receipt["image"] == docker.containers[WORKER]["Image"] == "sha256:new"
    assert receipt["config"] == release_mod._digest(docker.config())

    calls_before = len(docker.calls)
    assert _coordinator(tmp_path / "fresh", docker).drain_update() == "unchanged"
    after = docker.calls[calls_before:]
    assert not any(call[0] == "exec" and "hold" in call for call in after)
    assert not any(call[0] == "compose" and "up" in call for call in after)

    # 2. --incumbent bootstrap -> immediate drain-update is unchanged.
    inc_docker = FakeDocker(front_boot="")
    inc_docker.containers.pop(FRONT)
    inc_docker.containers.pop(WORKER)
    inc_docker.workers.clear()
    inc_docker.containers["legacy"] = inc_docker._row("legacy", "sha256:legacy", PortBindings=PUBLIC)
    assert _coordinator(tmp_path / "inc", inc_docker).bootstrap("legacy") == "completed"
    assert (tmp_path / "inc" / "state" / "receipt.json").is_file()
    inc_calls = len(inc_docker.calls)
    assert _coordinator(tmp_path / "inc", inc_docker).drain_update() == "unchanged"
    assert not any(call[0] == "exec" and "hold" in call for call in inc_docker.calls[inc_calls:])

    # 3. Failed bootstrap does NOT write receipt.json.
    failing = FakeDocker(front_boot="")
    failing.containers.pop(FRONT)
    failing.containers.pop(WORKER)
    failing.workers.clear()
    failing.probe_ok = False
    with pytest.raises(ReleaseError):
        _coordinator(tmp_path / "fail", failing).bootstrap(fresh=True)
    assert not (tmp_path / "fail" / "state" / "receipt.json").exists()


def test_pinned_hash_fallback_adopts_receiptless_container_and_respects_existing_receipt(tmp_path: Path) -> None:
    """When receipt.json is absent, _snapshot compares pinned target config hash (matching bootstrap/stack.json)."""
    docker = FakeDocker(front_boot="boot-old")
    docker.add_worker("sha256:new", "boot-old")
    docker.containers[WORKER]["Config"]["Labels"]["com.docker.compose.config-hash"] = "h-pinned"

    def hash_aware_runner(argv: Sequence[str], timeout: float) -> ProcessResult:
        args = list(argv)
        if "compose" in args and "config" in args and "--hash" in args:
            file_arg = args[args.index("-f") + 1]
            # Unpinned stack.yaml returns h-unpinned; pinned target probe JSON returns h-pinned.
            token = "h-pinned" if file_arg.endswith(".config-hash-probe.json") else "h-unpinned"
            return docker._ok(f"gateway {token}\n")
        return docker(argv, timeout)

    state_dir = tmp_path / "state"
    cfg = ReleaseConfig(
        state_dir=state_dir, compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET, poll_s=0.0, readiness_timeout_s=2.0,
    )
    coord = ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=hash_aware_runner), sleep=lambda _: None)
    assert coord.drain_update() == "unchanged"
    assert not (state_dir / ".config-hash-probe.json").exists()
    assert not any(call[0] == "exec" and "hold" in call for call in docker.calls)
    first_receipt = json.loads((state_dir / "receipt.json").read_text())
    assert first_receipt["container"] == docker.containers[WORKER]["Id"]

    # Once a receipt exists for this container, a top-level compose change (e.g. networks) MUST NOT be skipped
    # even though the service-only compose config hash still equals h-pinned.
    orig_config = docker.config
    docker.config = lambda: {**orig_config(), "networks": {"gw": {"labels": {"rev": "v2"}}}}  # type: ignore[method-assign]
    coord2 = ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=hash_aware_runner), sleep=lambda _: None)
    assert coord2.drain_update() == "completed"
    second_receipt = json.loads((state_dir / "receipt.json").read_text())
    assert second_receipt["config"] != first_receipt["config"]
    assert second_receipt["container"] != first_receipt["container"]


def test_same_image_replacement_and_rollback_require_force_recreate(tmp_path: Path) -> None:
    """Real Docker Compose skips recreation when service hash matches unless --force-recreate is passed."""
    docker = FakeDocker(front_boot="boot-old")
    docker.add_worker("sha256:new", "boot-old")
    docker.containers[WORKER]["Config"]["Labels"]["com.docker.compose.config-hash"] = "h-same"

    def realistic_compose_runner(argv: Sequence[str], timeout: float) -> ProcessResult:
        args = list(argv)
        if "compose" in args and "up" in args and args[-1] == "gateway":
            # Without --force-recreate, Compose leaves the existing sealed container untouched when hash matches.
            if "--force-recreate" not in args:
                return docker._ok("")
        return docker(argv, timeout)

    cfg = ReleaseConfig(
        state_dir=tmp_path / "ok-state", compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET, poll_s=0.0, readiness_timeout_s=0.2,
    )
    assert ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=realistic_compose_runner),
                              sleep=lambda _: None).drain_update() == "completed"
    assert docker.front.state == "serving" and docker.front.boot != "boot-old"
    up_calls = [c for c in docker.calls if c[0] == "compose" and "up" in c]
    assert up_calls and "--force-recreate" in up_calls[0]

    # Rollback also passes --force-recreate so an unchanged rollback spec still recreates a sealed/broken worker.
    rb_docker = FakeDocker()
    rb_docker.reuse_boot = True
    with pytest.raises(ReleaseError, match="new_worker_unready_rolled_back"):
        _coordinator(tmp_path / "rb-state", rb_docker).drain_update()
    rb_ups = [c for c in rb_docker.calls if c[0] == "compose" and "up" in c]
    assert len(rb_ups) == 2
    assert all("--force-recreate" in call for call in rb_ups)


def test_rollback_compose_preserves_healthcheck_and_disable_and_stop_timeout() -> None:
    """rollback_compose preserves Config.Healthcheck (durations, retries, NONE->disable) so rolled-back containers keep Health."""
    docker = FakeDocker()
    old = docker.containers[WORKER]
    old["Config"]["StopTimeout"] = 45
    old["Config"]["Healthcheck"] = {
        "Test": ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9223/health')"],
        "Interval": 10_000_000_000,
        "Timeout": 3_000_000_000,
        "StartPeriod": 500_000_000,
        "StartInterval": 250_000,
        "Retries": 3,
    }
    old["HostConfig"]["RestartPolicy"] = {"Name": "on-failure", "MaximumRetryCount": 5}

    snapshot = release_mod.rollback_compose(old, "proj", "gateway", WORKER)
    spec = snapshot["services"]["gateway"]
    assert spec["stop_grace_period"] == "45s"
    assert spec["restart"] == "on-failure:5"
    assert spec["healthcheck"] == {
        "test": ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9223/health')"],
        "interval": "10s",
        "timeout": "3s",
        "start_period": "500ms",
        "start_interval": "250us",
        "retries": 3,
    }

    disabled = json.loads(json.dumps(old))
    disabled["Config"]["Healthcheck"] = {"Test": ["NONE"]}
    assert release_mod.rollback_compose(disabled, "proj", "gateway", WORKER)["services"]["gateway"]["healthcheck"] == {
        "disable": True
    }
    assert release_mod._ns_duration(123) == "123ns"


def test_rolled_back_terminal_transaction_does_not_wedge_subsequent_sync(tmp_path: Path) -> None:
    """A rolled_back terminal transaction.json allows subsequent recover() and drain_update() to heal cleanly."""
    docker = FakeDocker()
    docker.new_worker_idle = False
    # Force an initial failure + automatic rollback leaving transaction.json in phase="rolled_back".
    now = [0.0]

    def tick(_s: float) -> None:
        now[0] += 1.0

    state_dir = tmp_path / "state"
    cfg = ReleaseConfig(
        state_dir=state_dir, compose_args=("-p", "proj", "-f", "stack.yaml"),
        frontdoor_container=FRONT, worker_container=WORKER, worker_target=TARGET, poll_s=0.0, readiness_timeout_s=2.0,
    )
    with pytest.raises(ReleaseError, match="new_worker_unready_rolled_back"):
        ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=docker), sleep=tick, clock=lambda: now[0]).drain_update()
    assert json.loads((state_dir / "transaction.json").read_text())["phase"] == "rolled_back"
    assert not (state_dir / "receipt.json").exists()
    assert not (state_dir / "target.json").exists() and not (state_dir / "rollback.json").exists()

    # Next sync: recover() sees already_serving and is NOT blocked by rolled_back transaction.json.
    assert ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=docker), sleep=lambda _: None).recover() == "already_serving"

    # Once the target image becomes healthy, drain_update() proceeds cleanly from rolled_back -> completed,
    # writes receipt.json, and a third sync is an immediate no-op ("unchanged").
    docker.new_worker_idle = True
    assert ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=docker), sleep=lambda _: None).drain_update() == "completed"
    assert json.loads((state_dir / "transaction.json").read_text())["phase"] == "completed"
    assert (state_dir / "receipt.json").is_file()
    calls_before = len(docker.calls)
    assert ReleaseCoordinator(cfg, docker=DockerControl(cfg, runner=docker), sleep=lambda _: None).drain_update() == "unchanged"
    assert not any(call[0] == "exec" and "hold" in call for call in docker.calls[calls_before:])


