"""Gateway release coordination: drain-update with rollback, cancel, first bootstrap and frontdoor recovery.

The frontdoor is never recreated by a worker release. Images are prepared
before entry. Draining has a bounded timeout (default 600s), and any
interruption, timeout, or error before the worker replacement begins cancels
the hold and resumes serving so the frontdoor is never left wedged. Docker
errors and timeouts are never treated as proof that an instance is gone. All
Docker output is captured because compose and inspect output may contain
credentials; pinned snapshots are ``0600`` and deleted when a transaction
reaches a terminal phase.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import fcntl
import hashlib
import json
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from mpcore.fs import write_file_locked
from mpcore.process import ProcessResult, run_argv

from .admission import (
    BOOTSTRAP_TRANSITIONS,
    RECOVERY_TRANSITIONS,
    RELEASE_TRANSITIONS,
    TERMINAL_PHASES,
    ReleaseStateMachine,
)

BEFORE_REPLACE = frozenset({"prepared", "holding", "draining", "sealed", "switching"})
CANCEL_REBOUND = frozenset({"cancel_resuming", "cancel_switching", "cancel_activating"})
Runner = Callable[[Sequence[str], float], ProcessResult]


class ReleaseError(RuntimeError):
    """A release step refused to proceed; ``str(exc)`` is a fixed, payload-free code."""


class ObservationStopped(BaseException):
    """The observer received SIGINT or SIGTERM; the persisted transaction is retained."""


def _emit_json(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, sort_keys=True), flush=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def protocol(obj: Any, field_name: str) -> dict[str, Any]:
    """Require a version-1 control payload with a nonempty identity field."""
    if not isinstance(obj, dict) or obj.get("version") != 1 or not isinstance(obj.get(field_name), str) or not obj[field_name]:
        raise ReleaseError("drain_capability_missing")
    return obj


def drain_faults(worker: dict[str, Any]) -> list[str]:
    faults: set[str] = set()
    declared = worker.get("drain_faults")
    if isinstance(declared, list):
        faults.update(x for x in declared if x in {"log_records_lost", "cleanup_failed"})
    if worker.get("accounting_intact") is False:
        faults.add("log_records_lost")
    if type(worker.get("cleanup_failed")) is int and worker["cleanup_failed"] > 0:
        faults.add("cleanup_failed")
    return sorted(faults)


_COUNTERS = ("roots", "children", "resources", "background", "cleanup_failed")


def counters_idle(worker: dict[str, Any]) -> bool:
    """Require every authoritative counter to be a known zero; absent never means zero."""
    pool, logs = worker.get("work_pool"), worker.get("logs")
    if not isinstance(pool, dict) or not isinstance(logs, dict):
        return False
    counts = [worker.get(key) for key in _COUNTERS]
    counts += [pool.get("pending"), pool.get("active"), logs.get("outstanding"), logs.get("in_flight")]
    if "persistence" in worker:
        persistence = worker["persistence"]
        if not isinstance(persistence, dict) or persistence.get("known") is not True:
            return False
        counts += [persistence.get("outstanding"), persistence.get("in_flight")]
    return (worker.get("accounting_intact") is True and not drain_faults(worker)
            and all(type(value) is int and value == 0 for value in counts))


def ready(worker: dict[str, Any]) -> bool:
    return worker.get("ready") is True and counters_idle(worker)


def worker_idle(worker: dict[str, Any]) -> bool:
    return (worker.get("version") == 1 and worker.get("state") == "serving"
            and worker.get("owner") in (None, "") and worker.get("idle") is True
            and isinstance(worker.get("boot_id"), str) and bool(worker["boot_id"]) and counters_idle(worker))


def readiness_blockers(worker: dict[str, Any]) -> list[str]:
    """Numeric and state blockers only; safe to emit in deployment logs."""
    blockers = []
    if worker.get("ready") is not True:
        blockers.append("worker_ready_false")
    if worker.get("accounting_intact") is not True:
        blockers.append("accounting_not_intact")
    sections = [("worker", worker, _COUNTERS), ("work_pool", worker.get("work_pool"), ("pending", "active")),
                ("logs", worker.get("logs"), ("outstanding", "in_flight"))]
    if "persistence" in worker:
        sections.append(("persistence", worker.get("persistence"), ("outstanding", "in_flight")))
    for name, section, keys in sections:
        if not isinstance(section, dict):
            blockers.append(f"{name}_unknown")
            continue
        for key in keys:
            value = section.get(key)
            if type(value) is not int or value != 0:
                blockers.append(f"{name}.{key}={value if type(value) is int else 'unknown'}")
    return blockers


def _identity(row: dict[str, Any] | None) -> dict[str, str]:
    if not row or not row.get("Id") or not row.get("Image") or not (row.get("State") or {}).get("Running"):
        raise ReleaseError("running_container_required")
    return {"id": row["Id"], "image": row["Image"]}


def _running(row: dict[str, Any] | None) -> bool:
    return row is not None and (row.get("State") or {}).get("Running") is True


def _ns_duration(ns: int) -> str:
    """Format a positive nanosecond duration into a Compose duration string."""
    if ns % 1_000_000_000 == 0:
        return f"{ns // 1_000_000_000}s"
    if ns % 1_000_000 == 0:
        return f"{ns // 1_000_000}ms"
    if ns % 1_000 == 0:
        return f"{ns // 1_000}us"
    return f"{ns}ns"


def rollback_compose(old: dict[str, Any], project: str, service: str, container_name: str) -> dict[str, Any]:
    """Snapshot a running container as a single-service compose project (its image, env, mounts, healthcheck, networks)."""
    config = old.get("Config") or {}
    host = old.get("HostConfig") or {}
    if host.get("PortBindings"):
        raise ReleaseError("published_worker_requires_bootstrap")
    stop_timeout = config.get("StopTimeout")
    stop_grace = f"{stop_timeout}s" if type(stop_timeout) is int and stop_timeout > 0 else "60s"
    spec: dict[str, Any] = {"image": old["Image"], "container_name": container_name,
                            "environment": list(config.get("Env") or []), "stop_grace_period": stop_grace}
    for old_key, new_key in (("Entrypoint", "entrypoint"), ("Cmd", "command"), ("WorkingDir", "working_dir"),
                             ("User", "user"), ("StopSignal", "stop_signal"), ("Hostname", "hostname")):
        if config.get(old_key):
            spec[new_key] = config[old_key]
    restart_policy = host.get("RestartPolicy") or {}
    if (restart := restart_policy.get("Name")):
        if restart == "on-failure" and restart_policy.get("MaximumRetryCount"):
            restart = f"{restart}:{restart_policy['MaximumRetryCount']}"
        spec["restart"] = restart
    if (labels := {k: v for k, v in (config.get("Labels") or {}).items() if not k.startswith("com.docker.compose.")}):
        spec["labels"] = labels
    if isinstance(hc := config.get("Healthcheck"), dict):
        test = hc.get("Test")
        if test == ["NONE"]:
            spec["healthcheck"] = {"disable": True}
        else:
            hc_spec: dict[str, Any] = {}
            if isinstance(test, list) and test:
                hc_spec["test"] = list(test)
            for old_key, new_key in (
                ("Interval", "interval"),
                ("Timeout", "timeout"),
                ("StartPeriod", "start_period"),
                ("StartInterval", "start_interval"),
            ):
                val = hc.get(old_key)
                if type(val) is int and val > 0:
                    hc_spec[new_key] = _ns_duration(val)
            retries = hc.get("Retries")
            if type(retries) is int and retries > 0:
                hc_spec["retries"] = retries
            if hc_spec:
                spec["healthcheck"] = hc_spec
    for old_key, new_key in (("Init", "init"), ("ReadonlyRootfs", "read_only"), ("Privileged", "privileged"),
                             ("CapAdd", "cap_add"), ("CapDrop", "cap_drop"), ("SecurityOpt", "security_opt"),
                             ("ExtraHosts", "extra_hosts"), ("ShmSize", "shm_size")):
        if host.get(old_key):
            spec[new_key] = host[old_key]
    if host.get("Tmpfs"):
        spec["tmpfs"] = [dest + (":" + opts if opts else "") for dest, opts in host["Tmpfs"].items()]
    spec["volumes"] = []
    volumes: dict[str, Any] = {}
    for index, mount in enumerate(old.get("Mounts") or []):
        kind = mount.get("Type")
        if kind == "tmpfs":
            continue
        if kind not in ("bind", "volume"):
            raise ReleaseError("rollback_mount_type_unsupported")
        source = mount["Source"]
        if kind == "volume":
            key = f"saved_volume_{index}"
            volumes[key] = {"external": True, "name": mount["Name"]}
            source = key
        spec["volumes"].append({"type": kind, "source": source, "target": mount["Destination"],
                                "read_only": not bool(mount.get("RW"))})
    spec["networks"] = {}
    networks: dict[str, Any] = {}
    for index, (name, data) in enumerate(((old.get("NetworkSettings") or {}).get("Networks") or {}).items()):
        key = f"saved_network_{index}"
        networks[key] = {"external": True, "name": name}
        spec["networks"][key] = {"aliases": [a for a in (data.get("Aliases") or []) if a not in (old["Id"], old["Id"][:12])]}
    if not networks:
        raise ReleaseError("worker_network_unavailable")
    result: dict[str, Any] = {"name": project, "services": {service: spec}, "networks": networks}
    if volumes:
        result["volumes"] = volumes
    return result


@dataclass(frozen=True)
class ReleaseConfig:
    """Coordinator settings. ``compose_args`` follow ``docker compose`` (for example ``-p``, ``-f``, ``--env-file``)."""

    state_dir: Path
    compose_args: tuple[str, ...]
    frontdoor_service: str = "frontdoor"
    worker_service: str = "gateway"
    frontdoor_container: str = "mactrl-frontdoor"
    worker_container: str = "mactrl-gateway"
    worker_target: str = "http://gateway:9223"
    public_port: int = 9223
    docker: str = "docker"
    docker_context: str | None = None
    frontdoor_ctl: tuple[str, ...] = ("/frontdoor", "ctl")
    worker_ctl: tuple[str, ...] = ("python3", "-m", "mpgateway.release", "lifecycle")
    worker_probe: tuple[str, ...] = ("python3", "-m", "mpgateway.release", "probe")
    incumbent_probe: tuple[str, ...] = (
        "python3", "-c",
        "import urllib.request,json,sys;"
        "r=urllib.request.urlopen(f'http://127.0.0.1:{sys.argv[1]}/v1/models',timeout=5);"
        "o=json.load(r);assert r.status==200 and len(o.get('data',[]))>0;print(len(o['data']))",
    )
    ingress_network: str | None = None
    poll_s: float = 2.0
    readiness_timeout_s: float = 120.0
    drain_timeout_s: float | None = 600.0
    warn_after_s: float = 60.0
    command_timeout_s: float = 30.0
    compose_timeout_s: float = 180.0
    graceful_stop_timeout_s: float = 6 * 3600.0

    @property
    def public_binding(self) -> dict[str, list[dict[str, str]]]:
        return {f"{self.public_port}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(self.public_port)}]}


class DockerControl:
    """Argv-only Docker adapter with bounded timeouts; stdout is parsed, never logged."""

    def __init__(self, config: ReleaseConfig, runner: Runner | None = None) -> None:
        self._config = config
        self._runner = runner or (lambda argv, timeout: run_argv(argv, timeout=timeout, max_output_bytes=16 * 1048576))
        self.context = config.docker_context

    def run(self, args: Sequence[str], *, timeout: float | None = None) -> str:
        argv = [self._config.docker, *(["--context", self.context] if self.context else []), *args]
        result = self._runner(argv, timeout or self._config.command_timeout_s)
        if result.timed_out:
            raise ReleaseError("control_command_timeout")
        if result.returncode != 0:
            raise ReleaseError("docker_command_failed:" + (args[0] if args else "unknown"))
        return result.stdout.decode("utf-8", errors="replace")

    def json(self, args: Sequence[str]) -> Any:
        try:
            return json.loads(self.run(args))
        except ValueError:
            raise ReleaseError("invalid_control_json") from None

    def names(self) -> set[str]:
        return set(self.run(["ps", "-a", "--format", "{{.Names}}"]).split())

    def inspect(self, name: str) -> dict[str, Any] | None:
        """Inspect a container; None only after a successful listing shows it absent."""
        if name not in self.names():
            return None
        rows = self.json(["inspect", name])
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise ReleaseError("container_identity_unavailable")
        return rows[0]

    def front(self, action: str, *, owner: str | None = None, worker_boot: str | None = None,
              target: str | None = None, instance: str | None = None) -> dict[str, Any]:
        args = ["exec", self._config.frontdoor_container, *self._config.frontdoor_ctl, action]
        for flag, value in (("--instance", instance), ("--owner", owner), ("--worker-boot", worker_boot),
                            ("--target", target)):
            if value is not None:
                args += [flag, value]
        return self.json(args)

    def worker(self, action: str, *, owner: str | None = None, boot: str | None = None) -> dict[str, Any]:
        args = ["exec", self._config.worker_container, *self._config.worker_ctl, action]
        if owner is not None:
            args += ["--owner", owner]
        if boot is not None:
            args += ["--boot", boot]
        return self.json(args)

    def probe_worker(self) -> None:
        self.run(["exec", self._config.worker_container, *self._config.worker_probe])

    def probe_container(self, container: str) -> None:
        """Probe any incumbent/legacy container using a self-contained stdlib HTTP probe."""
        cmd = list(self._config.incumbent_probe)
        if len(cmd) >= 2 and cmd[0] in ("python", "python3") and cmd[1] == "-c":
            cmd.append(str(self._config.public_port))
        self.run(["exec", container, *cmd])

    def current_context(self) -> str:
        """Resolve the active Docker context (explicit config, DOCKER_CONTEXT env, or `docker context show`)."""
        if self.context:
            return self.context
        env_ctx = (os.environ.get("DOCKER_CONTEXT") or "").strip()
        if env_ctx:
            self.context = env_ctx
            return env_ctx
        shown = self.run(["context", "show"]).strip()
        if not shown:
            raise ReleaseError("docker_context_unavailable")
        self.context = shown
        return shown

    def compose_config(self) -> dict[str, Any]:
        cfg = self.json(["compose", *self._config.compose_args, "config", "--format", "json"])
        if not isinstance(cfg, dict) or not isinstance(cfg.get("name"), str) or not cfg["name"]:
            raise ReleaseError("compose_project_missing")
        return cfg

    def config_hashes(self, service: str, *, project: str | None = None, file: Path | None = None) -> list[str]:
        if file is not None:
            args = ["compose", *(["-p", project] if project else []), "-f", str(file), "config", "--hash", service]
        else:
            args = ["compose", *self._config.compose_args, "config", "--hash", service]
        return self.run(args).split()

    def image_id(self, ref: str) -> str:
        images = self.json(["image", "inspect", ref])
        if not isinstance(images, list) or len(images) != 1 or not images[0].get("Id"):
            raise ReleaseError("prepared_image_required")
        return images[0]["Id"]

    def compose_up(self, project: str, file: Path, service: str, *, recreate: bool = True,
                   force_recreate: bool = False) -> None:
        if force_recreate and not recreate:
            raise ValueError("force_recreate and recreate=False are mutually exclusive")
        args = ["compose", "-p", project, "-f", str(file), "up", "-d", "--no-build", "--pull", "never", "--no-deps"]
        if force_recreate:
            args.append("--force-recreate")
        elif not recreate:
            args.append("--no-recreate")
        self.run([*args, service], timeout=self._config.compose_timeout_s)


def pin_services(cfg: dict[str, Any], services: Sequence[str], docker: DockerControl) -> dict[str, Any]:
    """Copy a resolved compose config with each named service pinned to its prepared image ID."""
    pinned = copy.deepcopy(cfg)
    for service in services:
        entry = (pinned.get("services") or {}).get(service)
        if not isinstance(entry, dict):
            raise ReleaseError("compose_service_missing")
        image_ref = entry.get("image") or f"{cfg['name']}-{service}"
        entry.pop("build", None)
        entry["image"] = docker.image_id(image_ref)
    return pinned


class ReleaseCoordinator:
    """Resumable release transactions persisted under ``config.state_dir`` and fenced by an observer lock."""

    def __init__(
        self, config: ReleaseConfig, *, docker: DockerControl | None = None,
        sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
        emit: Callable[..., None] = _emit_json,
    ) -> None:
        self.config = config
        self.root = Path(config.state_dir)
        self.docker = docker or DockerControl(config)
        self._sleep, self._clock, self._emit = sleep, clock, emit
        self.state_path = self.root / "transaction.json"
        self.receipt_path = self.root / "receipt.json"
        self.bootstrap_dir = self.root / "bootstrap"
        self.recovery_path = self.root / "recovery.json"
        self.machine: ReleaseStateMachine | None = None

    # -- persistence -------------------------------------------------------------------------
    def _ensure_root(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _read(self, path: Path) -> dict[str, Any] | None:
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, OSError):
            raise ReleaseError("deployment_state_unreadable") from None
        if not isinstance(obj, dict):
            raise ReleaseError("deployment_state_invalid")
        return obj

    def _write(self, path: Path, value: Any) -> None:
        self._ensure_root()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_file_locked(path, json.dumps(value, sort_keys=True).encode(), file_mode=0o600)

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Non-blocking exclusive observer lock: a second coordinator fails fast instead of waiting."""
        self._ensure_root()
        path = self.root / "observer.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReleaseError("another_deployment_observer_is_running") from None
            yield
        finally:
            os.close(fd)

    def _machine(self, path: Path, record: dict[str, Any] | None, transitions: Any,
                 cleanup: Sequence[Path] = ()) -> ReleaseStateMachine:
        def persist(value: dict[str, Any]) -> None:
            self._write(path, value)
            if value["phase"] in TERMINAL_PHASES:
                for leftover in cleanup:
                    leftover.unlink(missing_ok=True)
            self._emit("deployment_phase", phase=value["phase"], owner=value.get("owner"))

        return ReleaseStateMachine(transitions=transitions, record=record, persist=persist)

    @property
    def _state(self) -> dict[str, Any]:
        assert self.machine is not None
        return self.machine.record

    def _phase(self, phase: str, **fields: Any) -> None:
        assert self.machine is not None
        self.machine.advance(phase, **fields)

    def _pending(self, path: Path) -> bool:
        record = self._read(path)
        return bool(record) and record.get("phase") not in TERMINAL_PHASES

    def _use_context(self, record: dict[str, Any]) -> None:
        if record.get("docker_context"):
            self.docker.context = record["docker_context"]

    # -- shared observations -----------------------------------------------------------------
    def _front_status(self) -> dict[str, Any]:
        return protocol(self.docker.front("status"), "instance_id")

    def _worker_status(self) -> dict[str, Any]:
        return protocol(self.docker.worker("status"), "boot_id")

    def _owns(self, obj: dict[str, Any]) -> None:
        if obj.get("owner") != self._state["owner"]:
            raise ReleaseError("drain_owner_mismatch")

    def _current(self, *, old_worker: bool = True) -> dict[str, Any]:
        front_row = _identity(self.docker.inspect(self.config.frontdoor_container))
        if front_row["id"] != self._state["front_container"]:
            raise ReleaseError("frontdoor_container_changed")
        front = self._front_status()
        if front["instance_id"] != self._state["front_instance"]:
            raise ReleaseError("frontdoor_instance_changed")
        if old_worker and _identity(self.docker.inspect(self.config.worker_container))["id"] != self._state["old_container"]:
            raise ReleaseError("worker_container_changed")
        return front

    def _old_worker(self) -> dict[str, Any]:
        worker = self._worker_status()
        if worker["boot_id"] != self._state["old_boot"]:
            raise ReleaseError("worker_boot_changed")
        return worker

    def _front_boot(self) -> str:
        return "" if self._state.get("front_rebound") else self._state["old_boot"]

    def _check_drain_fault(self, worker: dict[str, Any]) -> None:
        faults = drain_faults(worker)
        if faults:
            self._phase("drain_failed", drain_faults=faults)
            raise ReleaseError("drain_failed:" + ",".join(faults))

    # -- drain-update ------------------------------------------------------------------------
    def drain_update(self) -> str:
        """Replace the worker behind a held frontdoor; roll back automatically if the new worker fails."""
        with self.lock():
            for path in (self.recovery_path, self.bootstrap_dir / "state.json", self.state_path):
                if self._pending(path):
                    raise ReleaseError("transaction_pending_use_continue")
            if not self._snapshot():
                return "unchanged"
            return self._continue()

    def _resolve_context(self) -> str:
        """Pin the initiating Docker context across subsequent continue/cancel/rollback runs."""
        if self.docker.context:
            return self.docker.context
        try:
            return self.docker.current_context()
        except ReleaseError:
            return ""

    def _snapshot(self) -> bool:
        cfg = self.docker.compose_config()
        services = cfg.get("services") or {}
        service = services.get(self.config.worker_service)
        if not isinstance(service, dict):
            raise ReleaseError("worker_service_missing")
        if service.get("ports"):
            raise ReleaseError("worker_must_not_publish_frontdoor_port")
        project = cfg["name"]
        target = pin_services(cfg, [self.config.worker_service], self.docker)
        target_image = target["services"][self.config.worker_service]["image"]
        old = self.docker.inspect(self.config.worker_container)
        old_id = _identity(old)
        front_id = _identity(self.docker.inspect(self.config.frontdoor_container))
        worker = self._worker_status()
        front = self._front_status()
        if worker.get("state") != "serving" or front.get("state") != "serving":
            raise ReleaseError("existing_drain_requires_continue_or_cancel")
        if front.get("worker_boot") != worker["boot_id"] or front.get("target") != self.config.worker_target:
            raise ReleaseError("frontdoor_worker_generation_mismatch")
        # Hash the full resolved compose config (including top-level networks and volumes).
        config_hash = _digest(cfg)
        receipt = self._read(self.receipt_path)
        if receipt == {"container": old_id["id"], "image": target_image, "config": config_hash}:
            self._emit("deployment_unchanged")
            return False
        docker_context = self._resolve_context()
        actual = ((old or {}).get("Config", {}).get("Labels") or {}).get("com.docker.compose.config-hash")
        has_container_receipt = isinstance(receipt, dict) and receipt.get("container") == old_id["id"]
        if not has_container_receipt and target_image == old_id["image"] and actual:
            expected_hashes = set(self.docker.config_hashes(self.config.worker_service))
            if actual not in expected_hashes:
                probe = self.root / ".config-hash-probe.json"
                try:
                    self._write(probe, target)
                    expected_hashes.update(
                        self.docker.config_hashes(self.config.worker_service, project=project, file=probe)
                    )
                finally:
                    probe.unlink(missing_ok=True)
            if actual in expected_hashes:
                self._write(self.receipt_path, {"container": old_id["id"], "image": target_image, "config": config_hash})
                self._emit("deployment_unchanged")
                return False
        assert old is not None
        rollback = rollback_compose(old, project, self.config.worker_service, self.config.worker_container)
        self._write(self.root / "target.json", target)
        self._write(self.root / "rollback.json", rollback)
        record = {
            "version": 1, "owner": uuid.uuid4().hex, "phase": "idle", "observer_pid": os.getpid(),
            "old_container": old_id["id"], "old_image": old_id["image"], "old_boot": worker["boot_id"],
            "front_container": front_id["id"], "front_instance": front["instance_id"],
            "target_image": target_image, "config_hash": config_hash, "project": project,
            "docker_context": docker_context,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        self.machine = self._release_machine(record)
        self._phase("prepared")
        return True

    def _release_machine(self, record: dict[str, Any]) -> ReleaseStateMachine:
        return self._machine(self.state_path, record, RELEASE_TRANSITIONS,
                             cleanup=(self.root / "target.json", self.root / "rollback.json"))

    def continue_release(self) -> str:
        """Resume a pending release, bootstrap or recovery exactly where its persisted phase left off."""
        with self.lock():
            if self._pending(self.bootstrap_dir / "state.json"):
                if self._pending(self.state_path):
                    raise ReleaseError("conflicting_deployment_transactions")
                return self._continue_bootstrap()
            if self._pending(self.recovery_path):
                return self._recover_locked(start=False)
            return self._continue()

    def _continue(self) -> str:
        if self.machine is None:
            record = self._read(self.state_path)
            if not record:
                raise ReleaseError("no_deployment_transaction")
            self.machine = self._release_machine(record)
        self._use_context(self._state)
        phase = self._state["phase"]
        if phase in TERMINAL_PHASES:
            self._emit("deployment_terminal", phase=phase)
            return phase
        if phase in CANCEL_REBOUND:
            return self._cancel_rebound()
        self._reconcile_front()
        if phase == "drain_failed":
            self._current()
            self._check_drain_fault(self._old_worker())
            self._phase("holding")
            phase = "holding"
        if phase == "replacing":
            front = self._current(old_worker=False)
            self._front_expected(front)
            found = self.docker.inspect(self.config.worker_container)
            if _running(found) and found["Id"] == self._state["old_container"]:
                if found["Image"] != self._state["old_image"]:
                    raise ReleaseError("old_worker_image_changed")
                worker = self._old_worker()
                self._owns(worker)
                if worker.get("state") != "sealed" or not ready(worker):
                    raise ReleaseError("old_worker_no_longer_sealed")
                self._replace()
            else:
                self._phase("starting")
            return self._finish_new()
        if phase in ("starting", "activating"):
            front = self._current(old_worker=False)
            self._front_expected(front, allow_activated=phase == "activating")
            return self._finish_new()
        if phase in ("rolling_back", "rollback_failed", "rollback_starting", "rollback_activating"):
            return self._rollback()
        if phase not in BEFORE_REPLACE:
            raise ReleaseError("deployment_phase_invalid")
        return self._drain_and_replace(phase)

    def _release_hold_before_replace(self, *, reason: str) -> bool:
        """Best-effort cancel of a pre-replacement hold so timeout/signal/error never wedges frontdoor."""
        if self.machine is None:
            return False
        phase = self._state.get("phase")
        if phase not in {"prepared", "holding", "draining", "sealed"}:
            return False
        owner, boot = self._state["owner"], self._state["old_boot"]
        try:
            front = self._current()
            worker = self._old_worker()
            if self._state.get("front_rebound"):
                self._owns(front)
                if front.get("state") != "holding":
                    return False
                self._phase("cancel_resuming")
                self._cancel_rebound()
                self._emit("drain_auto_cancelled", reason=reason, owner=owner)
                return True
            if front.get("state") == "holding":
                self._owns(front)
            elif front.get("state") != "serving":
                return False
            if worker.get("state") in ("draining", "sealed"):
                self._owns(worker)
                self.docker.worker("resume", owner=owner, boot=boot)
            if front.get("state") == "holding":
                self.docker.front("cancel", owner=owner, worker_boot=boot, instance=self._state["front_instance"])
            self._phase("cancelled")
            self._emit("drain_auto_cancelled", reason=reason, owner=owner)
            return True
        except ReleaseError:
            return False

    def _drain_and_replace(self, phase: str) -> str:
        front = self._current()
        self._old_worker()
        owner, boot = self._state["owner"], self._state["old_boot"]
        if front.get("state") == "serving":
            if phase != "prepared":
                raise ReleaseError("frontdoor_hold_lost")
            self.docker.front("hold", owner=owner, worker_boot=boot, instance=self._state["front_instance"])
            self._phase("holding")
        else:
            self._owns(front)
            if front.get("worker_boot") != self._front_boot():
                raise ReleaseError("frontdoor_worker_boot_changed")
        started = self._clock()
        last_warning = started
        drain_timeout = self.config.drain_timeout_s
        drain_deadline = (started + drain_timeout) if (drain_timeout is not None and drain_timeout > 0) else None
        try:
            while self._state["phase"] in ("prepared", "holding", "draining"):
                front = self._current()
                self._owns(front)
                if front.get("state") != "holding":
                    raise ReleaseError("unexpected_frontdoor_state")
                if type(front.get("active")) is not int or front["active"] < 0:
                    raise ReleaseError("frontdoor_active_unknown")
                worker = self._old_worker()
                if worker.get("state") in ("draining", "sealed"):
                    self._check_drain_fault(worker)
                if front["active"] == 0:
                    if worker.get("state") == "serving":
                        self.docker.worker("drain", owner=owner, boot=boot)
                        self._phase("draining")
                        worker = self._old_worker()
                    self._check_drain_fault(worker)
                    self._owns(worker)
                    if worker.get("state") not in ("draining", "sealed"):
                        raise ReleaseError("unexpected_worker_state")
                    if ready(worker):
                        self.docker.worker("seal", owner=owner, boot=boot)
                        sealed = self._old_worker()
                        self._owns(sealed)
                        if sealed.get("state") != "sealed" or not ready(sealed):
                            raise ReleaseError("seal_not_ready")
                        self._phase("sealed")
                        break
                now = self._clock()
                if drain_deadline is not None and now >= drain_deadline:
                    self._release_hold_before_replace(reason="drain_timeout")
                    raise ReleaseError("drain_timeout")
                if now - last_warning >= self.config.warn_after_s:
                    self._emit("drain_waiting", owner=owner, front_active=front["active"], queued=front.get("queued"),
                               state=worker.get("state"), blockers=readiness_blockers(worker))
                    last_warning = now
                self._sleep(self.config.poll_s)
        except (ObservationStopped, KeyboardInterrupt):
            self._release_hold_before_replace(reason="observer_stopped")
            raise
        except ReleaseError as exc:
            if str(exc) != "drain_timeout" and not str(exc).startswith("drain_failed"):
                self._release_hold_before_replace(reason=str(exc))
            raise
        if self._state["phase"] == "sealed":
            front = self._current()
            self._owns(front)
            if front.get("state") == "holding":
                self.docker.front("switching", owner=owner, worker_boot=self._front_boot(),
                                  instance=self._state["front_instance"])
            elif front.get("state") != "switching":
                raise ReleaseError("unexpected_frontdoor_state")
            self._phase("switching")
        front = self._current()
        self._owns(front)
        if front.get("state") != "switching" or front.get("active") != 0:
            raise ReleaseError("frontdoor_not_switching")
        self._phase("replacing")
        self._replace()
        return self._finish_new()

    def _replace(self) -> None:
        try:
            self.docker.compose_up(self._state["project"], self.root / "target.json", self.config.worker_service,
                                   force_recreate=True)
        except ReleaseError:
            self._phase("rolling_back")
            self._rollback()
            raise ReleaseError("new_worker_start_failed_rolled_back") from None
        self._phase("starting")

    def _reconcile_front(self) -> None:
        """Rebind a frontdoor that restarted mid-transaction; only a fresh, empty, held door qualifies."""
        row = _identity(self.docker.inspect(self.config.frontdoor_container))
        front = self._front_status()
        changed = row["id"] != self._state["front_container"] or front["instance_id"] != self._state["front_instance"]
        resuming = (self._state.get("front_rebound") and front.get("state") == "holding"
                    and front.get("owner") in (None, "", self._state["owner"]))
        if not changed and not resuming:
            return
        allowed = (None, "") if changed else (None, "", self._state["owner"])
        if (front.get("state") != "holding" or front.get("owner") not in allowed
                or front.get("active") != 0 or front.get("worker_boot") != ""):
            raise ReleaseError("frontdoor_restart_not_reconcilable")
        found = _identity(self.docker.inspect(self.config.worker_container))
        worker = self._worker_status()
        phase = self._state["phase"]
        if phase in BEFORE_REPLACE | {"drain_failed"} or (phase == "replacing" and found["id"] == self._state["old_container"]):
            if (found != {"id": self._state["old_container"], "image": self._state["old_image"]}
                    or worker["boot_id"] != self._state["old_boot"]
                    or worker.get("state") not in ("serving", "draining", "sealed")
                    or worker.get("owner") != (None if worker.get("state") == "serving" else self._state["owner"])):
                raise ReleaseError("reconcile_worker_identity_or_state_changed")
            if phase in {"sealed", "switching", "replacing"} and (worker.get("state") != "sealed" or not ready(worker)):
                raise ReleaseError("reconcile_worker_not_sealed")
        elif phase in {"starting", "activating", "rollback_activating"}:
            prefix = "rollback" if phase == "rollback_activating" else "new"
            expected_image = self._state["old_image" if prefix == "rollback" else "target_image"]
            if (found["image"] != expected_image or not worker_idle(worker)
                    or (self._state.get(prefix + "_container") and found["id"] != self._state[prefix + "_container"])
                    or (self._state.get(prefix + "_boot") and worker["boot_id"] != self._state[prefix + "_boot"])):
                raise ReleaseError("reconcile_replacement_identity_or_state_changed")
        else:
            raise ReleaseError("frontdoor_restart_phase_not_reconcilable")
        self._phase(phase, front_container=row["id"], front_instance=front["instance_id"], front_rebound=True)
        self.docker.front("hold", owner=self._state["owner"], instance=front["instance_id"])
        held = self._current(old_worker=False)
        self._owns(held)
        if held.get("state") != "holding" or held.get("active") != 0:
            raise ReleaseError("reconcile_hold_not_confirmed")
        if phase in {"switching", "replacing", "starting", "activating", "rollback_activating"}:
            self.docker.front("switching", owner=self._state["owner"], instance=front["instance_id"])

    def _front_expected(self, front: dict[str, Any], *, allow_activated: bool = False) -> None:
        phase = self._state.get("phase")
        expected = self._state.get("rollback_boot") if phase == "rollback_activating" else self._state.get("new_boot")
        if (allow_activated and expected and front.get("state") == "serving" and front.get("owner") in (None, "")
                and front.get("target") == self.config.worker_target and front.get("worker_boot") == expected):
            return
        self._owns(front)
        if front.get("state") != "switching" or front.get("active") != 0:
            raise ReleaseError("frontdoor_not_switching")

    def _wait_worker(self, expected_image: str) -> tuple[dict[str, str], dict[str, Any]]:
        deadline = self._clock() + self.config.readiness_timeout_s
        while self._clock() < deadline:
            front = self._current(old_worker=False)
            self._front_expected(front, allow_activated=self._state.get("phase") in ("activating", "rollback_activating"))
            try:
                row = self.docker.inspect(self.config.worker_container)
                found = _identity(row)
                status = self._worker_status()
                if (found["image"] == expected_image and not ((row or {}).get("HostConfig") or {}).get("PortBindings")
                        and worker_idle(status)):
                    return found, status
            except ReleaseError:
                pass
            self._sleep(self.config.poll_s)
        raise ReleaseError("replacement_readiness_failed")

    def _activated(self, prefix: str) -> None:
        front = self._current(old_worker=False)
        found = _identity(self.docker.inspect(self.config.worker_container))
        worker = self._worker_status()
        if (found["id"] != self._state[prefix + "_container"] or worker["boot_id"] != self._state[prefix + "_boot"]
                or found["image"] != self._state["old_image" if prefix == "rollback" else "target_image"]):
            raise ReleaseError("activation_worker_identity_changed")
        if front.get("state") == "serving":
            if (front.get("owner") not in (None, "") or front.get("worker_boot") != worker["boot_id"]
                    or front.get("target") != self.config.worker_target or worker.get("state") != "serving"
                    or worker.get("owner") not in (None, "")):
                raise ReleaseError("activation_not_confirmed")
            return
        self._front_expected(front)
        if not worker_idle(worker):
            raise ReleaseError("activation_worker_not_idle")
        self.docker.front("activate", owner=self._state["owner"], worker_boot=worker["boot_id"],
                          target=self.config.worker_target, instance=self._state["front_instance"])
        front = self._current(old_worker=False)
        worker = self._worker_status()
        found = _identity(self.docker.inspect(self.config.worker_container))
        if (front.get("state") != "serving" or front.get("owner") not in (None, "")
                or front.get("target") != self.config.worker_target
                or front.get("worker_boot") != self._state[prefix + "_boot"]
                or worker["boot_id"] != self._state[prefix + "_boot"] or found["id"] != self._state[prefix + "_container"]):
            raise ReleaseError("activation_not_confirmed")

    def _finish_new(self) -> str:
        if self._state.get("phase") == "activating":
            self._activated("new")
            self._write(self.receipt_path, {"container": self._state["new_container"], "image": self._state["target_image"],
                                           "config": self._state["config_hash"]})
            self._phase("completed")
            return "completed"
        try:
            found, worker = self._wait_worker(self._state["target_image"])
            if worker["boot_id"] == self._state["old_boot"]:
                raise ReleaseError("worker_generation_did_not_change")
        except ReleaseError as exc:
            if str(exc) not in ("replacement_readiness_failed", "worker_generation_did_not_change"):
                raise
            self._phase("rolling_back")
            self._rollback()
            raise ReleaseError("new_worker_unready_rolled_back") from None
        self._phase("activating", new_container=found["id"], new_boot=worker["boot_id"])
        self._activated("new")
        self._write(self.receipt_path, {"container": found["id"], "image": found["image"], "config": self._state["config_hash"]})
        self._phase("completed")
        return "completed"

    def _rollback(self) -> str:
        try:
            if self._state.get("phase") != "rollback_activating":
                self._front_expected(self._current(old_worker=False))
                if self._state.get("phase") != "rollback_starting":
                    self.docker.compose_up(self._state["project"], self.root / "rollback.json",
                                           self.config.worker_service, force_recreate=True)
                    self._phase("rollback_starting")
                found, worker = self._wait_worker(self._state["old_image"])
                self._phase("rollback_activating", rollback_container=found["id"], rollback_boot=worker["boot_id"])
            self._activated("rollback")
            self._phase("rolled_back")
            return "rolled_back"
        except ReleaseError:
            if self._state.get("phase") not in {"rollback_activating", "rollback_starting"}:
                self._phase("rollback_failed")
            raise ReleaseError("rollback_failed_admission_not_automatically_resumed") from None

    def rollback(self) -> str:
        """Explicitly restore the previous worker image after replacement began (or finish a pending rollback)."""
        with self.lock():
            record = self._read(self.state_path)
            if not record or record.get("phase") not in {"replacing", "starting", "rolling_back", "rollback_starting",
                                                         "rollback_activating", "rollback_failed"}:
                raise ReleaseError("rollback_only_after_replacement_started_use_cancel")
            self.machine = self._release_machine(record)
            self._use_context(record)
            if record["phase"] in ("replacing", "starting"):
                self._phase("rolling_back")
            return self._rollback()

    # -- cancel ------------------------------------------------------------------------------
    def cancel(self) -> str:
        """Resume the unchanged old worker; permitted only before the frontdoor switched."""
        with self.lock():
            record = self._read(self.state_path)
            if not record:
                raise ReleaseError("cancel_only_before_replacement")
            return self._cancel_loaded(record)

    def _cancel_rebound(self) -> str:
        """Resume the old worker and bind it to a rebooted, boot-empty frontdoor; intent persists per step."""
        def checked() -> tuple[dict[str, Any], dict[str, Any]]:
            front = self._current()
            if _identity(self.docker.inspect(self.config.worker_container))["image"] != self._state["old_image"]:
                raise ReleaseError("cancel_worker_identity_changed")
            return front, self._old_worker()

        front, worker = checked()
        owner, boot = self._state["owner"], self._state["old_boot"]
        target = self.config.worker_target
        if front.get("state") == "serving":
            if (self._state["phase"] != "cancel_activating" or front.get("owner") not in (None, "")
                    or front.get("worker_boot") != boot or front.get("target") != target
                    or worker.get("state") != "serving" or worker.get("owner") not in (None, "")):
                raise ReleaseError("cancel_activation_not_confirmed")
            self._phase("cancelled")
            return "cancelled"
        self._owns(front)
        if front.get("state") not in ("holding", "switching") or front.get("worker_boot") != "" or front.get("active") != 0:
            raise ReleaseError("cancel_rebound_gate_not_empty")
        if self._state["phase"] == "cancel_resuming":
            if front["state"] != "holding":
                raise ReleaseError("cancel_rebound_unexpected_switch")
            if worker.get("state") in ("draining", "sealed"):
                self._owns(worker)
                self.docker.worker("resume", owner=owner, boot=boot)
                front, worker = checked()
            if worker.get("state") != "serving" or worker.get("owner") not in (None, ""):
                raise ReleaseError("cancel_worker_resume_not_confirmed")
            self._phase("cancel_switching")
        if self._state["phase"] == "cancel_switching":
            if front["state"] == "holding":
                self.docker.front("switching", owner=owner, instance=self._state["front_instance"])
            front, worker = checked()
            self._owns(front)
            if front.get("state") != "switching" or front.get("active") != 0:
                raise ReleaseError("cancel_switch_not_confirmed")
            self._phase("cancel_activating")
        front, worker = checked()
        self._owns(front)
        if (front.get("state") != "switching" or front.get("worker_boot") != "" or front.get("active") != 0
                or worker.get("state") != "serving" or worker.get("owner") not in (None, "")):
            raise ReleaseError("cancel_activation_not_ready")
        self.docker.front("activate", owner=owner, worker_boot=boot, target=target, instance=self._state["front_instance"])
        front, worker = checked()
        if (front.get("state") != "serving" or front.get("owner") not in (None, "") or front.get("worker_boot") != boot
                or front.get("target") != target or worker.get("state") != "serving" or worker.get("owner") not in (None, "")):
            raise ReleaseError("cancel_activation_not_confirmed")
        self._phase("cancelled")
        return "cancelled"

    def status(self) -> dict[str, Any]:
        """Report pending transactions without Docker access or mutation."""
        out: dict[str, Any] = {}
        for name, path in (("release", self.state_path), ("bootstrap", self.bootstrap_dir / "state.json"),
                           ("recovery", self.recovery_path)):
            record = self._read(path)
            out[name] = ({k: record.get(k) for k in ("owner", "phase", "created_at", "old_container",
                                                     "front_container", "target_image")} if record else None)
        return out

    # -- first bootstrap of the public port --------------------------------------------------
    def bootstrap(self, incumbent: str | None = None, *, fresh: bool = False) -> str:
        """Bootstrap the held frontdoor plus private worker, either from an ``incumbent`` or ``fresh=True``.

        When ``incumbent`` is provided, it is stopped gracefully (no forced kill) but kept, so any
        failure before activation restores it with its original restart policy. When ``fresh=True``,
        no legacy incumbent container is expected or stopped; rollback simply removes the new containers.
        """
        if fresh and incumbent:
            raise ReleaseError("bootstrap_fresh_and_incumbent_mutually_exclusive")
        if not fresh and not incumbent:
            raise ReleaseError("bootstrap_requires_incumbent_or_fresh")
        with self.lock():
            for path in (self.state_path, self.recovery_path):
                if self._pending(path):
                    raise ReleaseError("deployment_or_recovery_pending")
            marker = self.bootstrap_dir / "state.json"
            if marker.exists():
                raise ReleaseError("bootstrap_state_exists_inspect_before_retry")
            names = self.docker.names()
            if self.config.frontdoor_container in names or self.config.worker_container in names:
                raise ReleaseError("frontdoor_exists_use_regular_update")
            old: dict[str, Any] | None = None
            restart: str | None = None
            if not fresh:
                assert incumbent is not None
                old = self.docker.inspect(incumbent)
                if not _running(old):
                    raise ReleaseError("incumbent_not_running")
                assert old is not None
                if (old.get("HostConfig") or {}).get("PortBindings") != self.config.public_binding:
                    raise ReleaseError("unexpected_incumbent_port_bindings")
                policy = (old.get("HostConfig") or {}).get("RestartPolicy") or {}
                restart = policy.get("Name") or "no"
                if restart == "on-failure" and policy.get("MaximumRetryCount"):
                    restart += f":{policy['MaximumRetryCount']}"
            cfg = self.docker.compose_config()
            services = cfg.get("services") or {}
            if (services.get(self.config.worker_service) or {}).get("ports"):
                raise ReleaseError("worker_must_be_private")
            if self.config.frontdoor_service not in services:
                raise ReleaseError("frontdoor_service_missing")
            config_hash = _digest(cfg)
            stack = pin_services(cfg, [self.config.frontdoor_service, self.config.worker_service], self.docker)
            self._write(self.bootstrap_dir / "stack.json", stack)
            record = {
                "version": 1, "phase": "idle", "owner": uuid.uuid4().hex, "fresh": fresh,
                "incumbent": incumbent,
                "incumbent_id": old["Id"] if old is not None else None,
                "incumbent_image": old["Image"] if old is not None else None,
                "restart": restart,
                "worker_image": stack["services"][self.config.worker_service]["image"],
                "front_image": stack["services"][self.config.frontdoor_service]["image"],
                "config_hash": config_hash,
                "project": cfg["name"], "docker_context": self._resolve_context(),
            }
            self.machine = self._bootstrap_machine(record)
            self._phase("prepared")
            try:
                if not fresh:
                    assert incumbent is not None
                    self._phase("stopping_incumbent")
                    self.docker.run(["update", "--restart=no", incumbent])
                    self.docker.run(["stop", "--time=-1", incumbent], timeout=self.config.graceful_stop_timeout_s)
                self._phase("starting_frontdoor_held")
                self.docker.compose_up(record["project"], self.bootstrap_dir / "stack.json", self.config.frontdoor_service)
                front = self._wait(self._held_empty_front)
                row = _identity(self.docker.inspect(self.config.frontdoor_container))
                self._phase("starting_worker", front_id=row["id"], front_instance=front["instance_id"])
                self.docker.compose_up(record["project"], self.bootstrap_dir / "stack.json", self.config.worker_service)
                worker_row, worker = self._wait(self._bootstrap_worker_ready)
                self.docker.probe_worker()
                self.docker.front("hold", owner=self._state["owner"], instance=front["instance_id"])
                self.docker.front("switching", owner=self._state["owner"], instance=front["instance_id"])
                self._phase("activating", new_id=worker_row["Id"], new_boot=worker["boot_id"])
                return self._finish_bootstrap()
            except BaseException:
                if self._state["phase"] not in ("activating", "completed"):
                    self._rollback_bootstrap()
                raise

    def _bootstrap_machine(self, record: dict[str, Any]) -> ReleaseStateMachine:
        return self._machine(self.bootstrap_dir / "state.json", record, BOOTSTRAP_TRANSITIONS,
                             cleanup=(self.bootstrap_dir / "stack.json",))

    def _wait(self, check: Callable[[], Any]) -> Any:
        deadline = self._clock() + self.config.readiness_timeout_s
        while self._clock() < deadline:
            try:
                value = check()
            except (ReleaseError, KeyError, ValueError):
                value = None
            if value:
                return value
            self._sleep(self.config.poll_s)
        raise ReleaseError("release_readiness_timeout")

    def _held_empty_front(self) -> dict[str, Any] | None:
        front = self._front_status()
        if (front.get("state") != "holding" or front.get("worker_boot") != "" or front.get("owner") not in (None, "")
                or front.get("active") != 0):
            return None
        return front

    def _bootstrap_worker_ready(self) -> tuple[dict[str, Any], dict[str, Any]] | None:
        row = self.docker.inspect(self.config.worker_container)
        if (not _running(row) or row["Image"] != self._state["worker_image"]  # type: ignore[index]
                or (row.get("HostConfig") or {}).get("PortBindings")):  # type: ignore[union-attr]
            return None
        status = self._worker_status()
        return (row, status) if worker_idle(status) else None  # type: ignore[return-value]

    def _finish_bootstrap(self) -> str:
        def check() -> tuple[dict[str, Any], dict[str, Any]]:
            front = self._front_status()
            row = self.docker.inspect(self.config.worker_container)
            worker = self._worker_status()
            front_row = _identity(self.docker.inspect(self.config.frontdoor_container))
            if (front_row["id"] != self._state["front_id"] or front.get("instance_id") != self._state["front_instance"]
                    or not _running(row) or row["Id"] != self._state["new_id"]  # type: ignore[index]
                    or row["Image"] != self._state["worker_image"]  # type: ignore[index]
                    or (row.get("HostConfig") or {}).get("PortBindings")  # type: ignore[union-attr]
                    or worker.get("boot_id") != self._state["new_boot"] or worker.get("state") != "serving"
                    or worker.get("owner") not in (None, "")):
                raise ReleaseError("activation_identity_changed")
            return front, worker

        front, worker = check()
        if front.get("state") != "serving":
            if (front.get("state") != "switching" or front.get("owner") != self._state["owner"]
                    or front.get("active") != 0 or not worker_idle(worker)):
                raise ReleaseError("activation_not_ready")
            self.docker.front("activate", owner=self._state["owner"], instance=self._state["front_instance"],
                              worker_boot=self._state["new_boot"], target=self.config.worker_target)
            front, worker = check()
        if (front.get("state") != "serving" or front.get("owner") not in (None, "")
                or front.get("worker_boot") != self._state["new_boot"] or front.get("target") != self.config.worker_target):
            raise ReleaseError("activation_not_confirmed")
        if self._state.get("config_hash"):
            self._write(self.receipt_path, {
                "container": self._state["new_id"],
                "image": self._state["worker_image"],
                "config": self._state["config_hash"],
            })
        self._phase("completed")
        self._emit("bootstrap_verified", worker_private=True, generation_matched=True)
        return "completed"

    def _rollback_bootstrap(self) -> str:
        self._phase("rolling_back")
        names = self.docker.names()
        incumbent = self._state.get("incumbent")
        if self.config.frontdoor_container in names:
            front_inspect = self.docker.inspect(self.config.frontdoor_container)
            if _running(front_inspect):
                front = self._front_status()
                front_row = _identity(front_inspect)
                if (front.get("state") not in ("holding", "switching") or front.get("owner") not in (None, "", self._state["owner"])
                        or front.get("active") != 0
                        or (self._state.get("front_id") and front_row["id"] != self._state["front_id"])):
                    raise ReleaseError("rollback_frontdoor_not_held")
        if self.config.worker_container in names:
            row = self.docker.inspect(self.config.worker_container)
            if _running(row) and not worker_idle(self._worker_status()):
                raise ReleaseError("rollback_worker_not_safely_idle")
            self.docker.run(["rm", "-f", self.config.worker_container], timeout=60)
        if self.config.frontdoor_container in names:
            self.docker.run(["rm", "-f", self.config.frontdoor_container], timeout=60)
        if incumbent:
            current = self.docker.inspect(incumbent)
            if current is None or current["Id"] != self._state["incumbent_id"] or current["Image"] != self._state["incumbent_image"]:
                raise ReleaseError("rollback_incumbent_identity_changed")
            self.docker.run(["update", f"--restart={self._state['restart']}", incumbent])
            if not _running(current):
                self.docker.run(["start", incumbent], timeout=60)

            def restored() -> bool:
                row = self.docker.inspect(incumbent)
                if not (_running(row) and (row.get("HostConfig") or {}).get("PortBindings") == self.config.public_binding):  # type: ignore[union-attr]
                    return False
                self.docker.probe_container(incumbent)
                return True

            self._wait(restored)
        self._phase("rolled_back")
        return "rolled_back"

    def _continue_bootstrap(self) -> str:
        record = self._read(self.bootstrap_dir / "state.json")
        if not record:
            raise ReleaseError("no_bootstrap_transaction")
        self.machine = self._bootstrap_machine(record)
        self._use_context(record)
        if record["phase"] in TERMINAL_PHASES:
            return record["phase"]
        if record["phase"] == "activating":
            return self._finish_bootstrap()
        return self._rollback_bootstrap()

    # -- recovery ----------------------------------------------------------------------------
    def recover(self, *, start: bool = False, release_orphan: bool = False) -> str:
        """Bind a holding (or stale-generation) frontdoor to the running worker.

        When ``release_orphan`` is True (and the observer lock is acquired, proving no live
        release observer holds it), an orphaned pre-replace release transaction left in
        ``prepared|holding|draining|sealed|drain_failed`` is cleanly cancelled instead of
        leaving the frontdoor permanently wedged.
        """
        with self.lock():
            if self._pending(self.bootstrap_dir / "state.json"):
                raise ReleaseError("deployment_pending_use_continue")
            if self._pending(self.state_path):
                record = self._read(self.state_path)
                pre_replace = {"prepared", "holding", "draining", "sealed", "drain_failed"} | CANCEL_REBOUND
                if release_orphan and record and record.get("phase") in pre_replace:
                    self._cancel_loaded(record)
                    self._emit("orphaned_release_cancelled", owner=record.get("owner"), phase=record.get("phase"))
                else:
                    raise ReleaseError("deployment_pending_use_continue")
            return self._recover_locked(start=start)

    def _cancel_loaded(self, record: dict[str, Any]) -> str:
        """Cancel an already-loaded pre-replace release transaction while the observer lock is held."""
        allowed = {"prepared", "holding", "draining", "sealed", "drain_failed"} | CANCEL_REBOUND
        if not record or record.get("phase") not in allowed:
            raise ReleaseError("cancel_only_before_replacement")
        self.machine = self._release_machine(record)
        self._use_context(record)
        front = self._current()
        worker = self._old_worker()
        owner, boot = self._state["owner"], self._state["old_boot"]
        if self._state["phase"] in CANCEL_REBOUND:
            return self._cancel_rebound()
        if self._state.get("front_rebound"):
            self._owns(front)
            if front.get("state") != "holding":
                raise ReleaseError("cancel_after_switching_forbidden")
            if _identity(self.docker.inspect(self.config.worker_container))["image"] != self._state["old_image"]:
                raise ReleaseError("cancel_worker_identity_changed")
            self._phase("cancel_resuming")
            return self._cancel_rebound()
        if front.get("state") == "holding":
            self._owns(front)
        elif front.get("state") != "serving":
            raise ReleaseError("cancel_after_switching_forbidden")
        if worker.get("state") in ("draining", "sealed"):
            self._owns(worker)
            self.docker.worker("resume", owner=owner, boot=boot)
        if front.get("state") == "holding":
            self.docker.front("cancel", owner=owner, worker_boot=boot, instance=self._state["front_instance"])
        self._phase("cancelled")
        return "cancelled"

    def _ensure_ingress(self) -> None:
        network = self.config.ingress_network
        if network is None:
            return
        front = self.docker.inspect(self.config.frontdoor_container)
        if not _running(front):
            raise ReleaseError("frontdoor_not_running")
        assert front is not None
        if (front.get("HostConfig") or {}).get("PortBindings") != self.config.public_binding:
            raise ReleaseError("frontdoor_loopback_binding_required")
        if network not in ((front.get("NetworkSettings") or {}).get("Networks") or {}):
            self.docker.run(["network", "connect", network, self.config.frontdoor_container])
            self._emit("frontdoor_ingress_attached")
        current = self.docker.inspect(self.config.frontdoor_container)
        if not current or current.get("Id") != front.get("Id"):
            raise ReleaseError("frontdoor_container_changed")

    def _recover_locked(self, *, start: bool) -> str:
        if start:
            self.docker.run(["compose", *self.config.compose_args, "up", "-d", "--no-recreate", "--no-build",
                             "--pull", "never"], timeout=self.config.compose_timeout_s)
        self._ensure_ingress()
        record = self._read(self.recovery_path)
        if record and record.get("phase") == "completed":
            record = None
        current_context = self._resolve_context()
        if record and record.get("docker_context") and record["docker_context"] != current_context:
            raise ReleaseError("recovery_docker_context_changed")

        class _FatalRecoverError(RuntimeError):
            pass

        def _fetch_front() -> tuple[dict[str, Any], dict[str, str]]:
            front = self._front_status()
            row = _identity(self.docker.inspect(self.config.frontdoor_container))
            return front, row

        def front_status(*, wait: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
            front, row = self._wait(_fetch_front) if wait else _fetch_front()
            if record and (front["instance_id"] != self._state["front_instance"] or row["id"] != self._state["front_container"]):
                raise ReleaseError("frontdoor_instance_or_container_changed")
            return front, row

        def _fetch_worker() -> tuple[dict[str, Any], dict[str, str]]:
            row = self.docker.inspect(self.config.worker_container)
            if ((row or {}).get("HostConfig") or {}).get("PortBindings"):
                raise _FatalRecoverError("worker_must_be_private")
            found = _identity(row)
            worker = self._worker_status()
            return worker, found

        def worker_status(*, pinned: bool = False, wait: bool = False) -> tuple[dict[str, Any], dict[str, str]]:
            try:
                worker, found = self._wait(_fetch_worker) if wait else _fetch_worker()
            except _FatalRecoverError as exc:
                raise ReleaseError(str(exc)) from None
            if pinned and (found["id"] != self._state["worker_container"] or found["image"] != self._state["worker_image"]
                           or worker["boot_id"] != self._state["worker_boot"]):
                raise ReleaseError("worker_identity_changed")
            return worker, found

        target = self.config.worker_target
        if record:
            self.machine = self._machine(self.recovery_path, record, RECOVERY_TRANSITIONS)
        front, front_row = front_status(wait=start)
        if not record:
            if front.get("owner") not in (None, ""):
                raise ReleaseError("frontdoor_active_owner_use_continue")
            if front.get("state") not in ("holding", "serving"):
                raise ReleaseError("frontdoor_state_not_recoverable")
            worker, _ = worker_status(wait=start)
            if front.get("state") == "serving" and front.get("worker_boot") == worker["boot_id"] and front.get("target") == target:
                if worker.get("state") != "serving" or worker.get("owner") not in (None, ""):
                    raise ReleaseError("worker_not_serving")
                self._emit("frontdoor_recovery_already_serving")
                return "already_serving"
            if front.get("state") == "holding" and front.get("worker_boot") != "":
                raise ReleaseError("held_frontdoor_has_unknown_generation")
            record = {"version": 1, "phase": "idle", "owner": uuid.uuid4().hex, "front_instance": front["instance_id"],
                      "front_container": front_row["id"], "old_boot": front.get("worker_boot"),
                      "docker_context": current_context}
            self.machine = self._machine(self.recovery_path, record, RECOVERY_TRANSITIONS)
            self._phase("prepared")
        owner, instance = self._state["owner"], self._state["front_instance"]
        if self._state["phase"] == "activating" and front.get("state") == "serving":
            worker, _ = worker_status(pinned=True, wait=start)
            if (front.get("owner") not in (None, "") or front.get("worker_boot") != self._state["worker_boot"]
                    or front.get("target") != target or worker.get("state") != "serving"
                    or worker.get("owner") not in (None, "")):
                raise ReleaseError("frontdoor_activation_not_confirmed")
            self._phase("completed")
            self._emit("frontdoor_recovered", worker_generation=worker["boot_id"])
            return "completed"
        if self._state["phase"] == "prepared":
            self.docker.front("hold", owner=owner, instance=instance, worker_boot=self._state["old_boot"])
            self._phase("holding")
        deadline = self._clock() + self.config.readiness_timeout_s
        last_error = "worker_not_idle"
        while True:
            front, _ = front_status()
            if front.get("owner") != owner or front.get("state") not in ("holding", "switching"):
                raise ReleaseError("frontdoor_hold_not_confirmed")
            if type(front.get("active")) is not int or front["active"] < 0:
                raise ReleaseError("frontdoor_active_unknown")
            worker, found = worker_status(pinned=self._state["phase"] in ("switching", "activating"))
            if drain_faults(worker):
                raise ReleaseError("worker_drain_failed")
            if front["active"] == 0 and worker_idle(worker):
                break
            last_error = "frontdoor_active_requests" if front["active"] else "worker_not_idle"
            if self._clock() >= deadline:
                raise ReleaseError(last_error)
            self._sleep(self.config.poll_s)
        if front["state"] == "holding":
            self._phase("switching", worker_container=found["id"], worker_image=found["image"], worker_boot=worker["boot_id"])
            self.docker.front("switching", owner=owner, instance=instance)
        front, _ = front_status()
        if front.get("state") != "switching" or front.get("owner") != owner or front.get("active") != 0:
            raise ReleaseError("frontdoor_switch_not_confirmed")
        worker, _ = worker_status(pinned=True)
        if not worker_idle(worker):
            raise ReleaseError("worker_not_idle")
        self._phase("activating")
        self.docker.front("activate", owner=owner, instance=instance, worker_boot=self._state["worker_boot"], target=target)
        front, _ = front_status()
        worker_status(pinned=True)
        if (front.get("state") != "serving" or front.get("owner") not in (None, "")
                or front.get("worker_boot") != self._state["worker_boot"] or front.get("target") != target):
            raise ReleaseError("frontdoor_activation_not_confirmed")
        self._phase("completed")
        self._emit("frontdoor_recovered", worker_generation=self._state["worker_boot"])
        return "completed"


# -- in-container helpers -------------------------------------------------------------------------
def lifecycle_request(action: str, *, port: int = 9223, owner: str | None = None, boot: str | None = None,
                      timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
    """Call the worker's loopback ``/__lifecycle`` API; return (HTTP status, JSON body)."""
    url = f"http://127.0.0.1:{port}/__lifecycle/{action}"
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        if action == "status":
            response = client.get(url)
        else:
            response = client.post(url, json={"owner": owner, "boot": boot})
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("lifecycle response is not an object")
    return response.status_code, body


def probe_models(*, port: int = 9223, timeout: float = 5.0) -> int:
    """Return the number of models the worker lists; raise if the list is missing or empty."""
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        response = client.get(f"http://127.0.0.1:{port}/v1/models")
    data = response.json().get("data") if response.status_code == 200 else None
    if not isinstance(data, list) or not data:
        raise ValueError("worker model list is empty or unavailable")
    return len(data)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ucp-release",
                                     description="Coordinate gateway worker releases behind the stable frontdoor.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("drain-update", "continue", "cancel", "rollback", "status", "bootstrap", "recover"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--state-dir", type=Path, required=True)
        cmd.add_argument("--frontdoor-container", default=None)
        cmd.add_argument("--worker-container", default=None)
        cmd.add_argument("--frontdoor-service", default=ReleaseConfig.frontdoor_service)
        cmd.add_argument("--worker-service", default=ReleaseConfig.worker_service)
        cmd.add_argument("--worker-target", default=ReleaseConfig.worker_target)
        cmd.add_argument("--public-port", type=int, default=ReleaseConfig.public_port)
        cmd.add_argument("--docker-context", default=None)
        cmd.add_argument("--ingress-network", default=None)
        cmd.add_argument("--poll", type=float, default=ReleaseConfig.poll_s)
        cmd.add_argument("--readiness-timeout", type=float, default=ReleaseConfig.readiness_timeout_s)
        if name == "drain-update":
            cmd.add_argument("--drain-timeout", type=float, default=ReleaseConfig.drain_timeout_s,
                             help="Bounded wait in seconds before cancelling drain and releasing frontdoor.")
        if name == "bootstrap":
            mode = cmd.add_mutually_exclusive_group(required=True)
            mode.add_argument("--incumbent", default=None, help="Container currently publishing the public port.")
            mode.add_argument("--fresh", action="store_true", help="Cold-start bootstrap with no running incumbent.")
        if name == "recover":
            cmd.add_argument("--start", action="store_true", help="Run compose up --no-recreate first.")
            cmd.add_argument("--release-orphan", action="store_true",
                             help="Cancel an orphaned pre-replace hold whose observer is no longer running.")
    life = sub.add_parser("lifecycle", help="Inside the worker container: call the loopback lifecycle API.")
    life.add_argument("action", choices=("status", "drain", "seal", "resume"))
    life.add_argument("--owner")
    life.add_argument("--boot")
    life.add_argument("--port", type=int, default=int(os.environ.get("MPGATEWAY_PORT", "9223")))
    probe = sub.add_parser("probe", help="Inside the worker container: require a nonempty /v1/models list.")
    probe.add_argument("--port", type=int, default=int(os.environ.get("MPGATEWAY_PORT", "9223")))
    return parser


def _resolve_container_names(
    config: ReleaseConfig,
    *,
    frontdoor_explicit: str | None,
    worker_explicit: str | None,
    docker: DockerControl | None = None,
) -> ReleaseConfig:
    """Resolve container names from compose config when CLI flags were omitted."""
    if (frontdoor_explicit is not None and worker_explicit is not None) or not config.compose_args:
        return config
    ctrl = docker or DockerControl(config)
    try:
        cfg = ctrl.compose_config()
    except ReleaseError:
        return config
    services = cfg.get("services") or {}
    frontdoor_name = frontdoor_explicit
    if frontdoor_name is None:
        entry = services.get(config.frontdoor_service)
        cname = entry.get("container_name") if isinstance(entry, dict) else None
        frontdoor_name = cname.strip() if isinstance(cname, str) and cname.strip() else config.frontdoor_container
    worker_name = worker_explicit
    if worker_name is None:
        entry = services.get(config.worker_service)
        cname = entry.get("container_name") if isinstance(entry, dict) else None
        worker_name = cname.strip() if isinstance(cname, str) and cname.strip() else config.worker_container
    if frontdoor_name == config.frontdoor_container and worker_name == config.worker_container:
        return config
    return ReleaseConfig(
        state_dir=config.state_dir,
        compose_args=config.compose_args,
        frontdoor_service=config.frontdoor_service,
        worker_service=config.worker_service,
        frontdoor_container=frontdoor_name,
        worker_container=worker_name,
        worker_target=config.worker_target,
        public_port=config.public_port,
        docker=config.docker,
        docker_context=config.docker_context,
        frontdoor_ctl=config.frontdoor_ctl,
        worker_ctl=config.worker_ctl,
        worker_probe=config.worker_probe,
        ingress_network=config.ingress_network,
        poll_s=config.poll_s,
        readiness_timeout_s=config.readiness_timeout_s,
        drain_timeout_s=config.drain_timeout_s,
        warn_after_s=config.warn_after_s,
        command_timeout_s=config.command_timeout_s,
        compose_timeout_s=config.compose_timeout_s,
        graceful_stop_timeout_s=config.graceful_stop_timeout_s,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point; compose arguments follow ``--`` (everything after ``docker compose``)."""
    args_in = list(sys.argv[1:] if argv is None else argv)
    compose_args: list[str] = []
    if "--" in args_in:
        index = args_in.index("--")
        compose_args, args_in = args_in[index + 1:], args_in[:index]
    args = _parser().parse_args(args_in)
    if args.command == "lifecycle":
        try:
            code, body = lifecycle_request(args.action, port=args.port, owner=args.owner, boot=args.boot)
        except (httpx.HTTPError, ValueError):
            print(json.dumps({"error": "lifecycle_control_unavailable"}))
            return 1
        print(json.dumps(body, sort_keys=True))
        return 0 if code == 200 and "error" not in body else 1
    if args.command == "probe":
        try:
            print(probe_models(port=args.port))
        except (httpx.HTTPError, ValueError):
            print(json.dumps({"error": "worker_probe_failed"}))
            return 1
        return 0
    needs_compose = args.command in ("drain-update", "bootstrap") or (args.command == "recover" and args.start)
    if needs_compose and not compose_args:
        print(json.dumps({"error": "compose_arguments_required"}))
        return 2
    os.umask(0o077)
    config = ReleaseConfig(
        state_dir=args.state_dir, compose_args=tuple(compose_args), frontdoor_service=args.frontdoor_service,
        worker_service=args.worker_service,
        frontdoor_container=args.frontdoor_container or ReleaseConfig.frontdoor_container,
        worker_container=args.worker_container or ReleaseConfig.worker_container,
        worker_target=args.worker_target, public_port=args.public_port,
        docker_context=args.docker_context, ingress_network=args.ingress_network, poll_s=args.poll,
        readiness_timeout_s=args.readiness_timeout,
        drain_timeout_s=getattr(args, "drain_timeout", ReleaseConfig.drain_timeout_s),
    )
    if args.command != "status":
        config = _resolve_container_names(
            config,
            frontdoor_explicit=args.frontdoor_container,
            worker_explicit=args.worker_container,
        )
    coordinator = ReleaseCoordinator(config)
    if args.command == "status":
        _emit_json("deployment_status", **coordinator.status())
        return 0

    def stop(_signum: int, _frame: Any) -> None:
        raise ObservationStopped()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    actions: dict[str, Callable[[], str]] = {
        "drain-update": coordinator.drain_update, "continue": coordinator.continue_release,
        "cancel": coordinator.cancel, "rollback": coordinator.rollback,
        "bootstrap": lambda: coordinator.bootstrap(args.incumbent, fresh=args.fresh),
        "recover": lambda: coordinator.recover(start=args.start, release_orphan=getattr(args, "release_orphan", False)),
    }
    try:
        result = actions[args.command]()
    except ObservationStopped:
        _emit_json("observer_stopped", transaction_retained=False, instruction="frontdoor_hold_released_if_pre_replace")
        return 130
    except ReleaseError as exc:
        _emit_json("deployment_blocked", code=str(exc), admission_not_automatically_resumed=True)
        return 1
    _emit_json("deployment_result", phase=result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
