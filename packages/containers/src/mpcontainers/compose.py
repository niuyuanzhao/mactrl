"""Compose reconciliation and explicit OrbStack lifecycle commands."""

from __future__ import annotations

import json
import math
import os
import socket
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Annotated

import yaml
from pydantic import BaseModel, Field, TypeAdapter

from mpcore.fs import WriteReceipt, file_lock, sha256_hex, write_file_locked
from mpcore.process import ProcessResult, run_argv
from mpcore.reconcile import PlanAction, ResourceAdapter, ResourceItem

from .specs import BindMountSpec, ContainerObservation, OrbStackStatus, StackSpec, _PROJECT_NAME, _SELECTOR


_ArgvRunner = Callable[[Sequence[str]], ProcessResult]
_READ_LIMIT = 1_048_576
_read_argv = partial(run_argv, max_output_bytes=_READ_LIMIT)


def _docker_argv(context: str | None, *args: str) -> list[str]:
    return ["docker", "--context", context or "default", *args]


def _compose_argv(stack: StackSpec, subcommand: Sequence[str]) -> list[str]:
    argv = _docker_argv(stack.docker_context, "compose", "--file", str(stack.compose_file.absolute()))
    if stack.project_name is not None:
        argv.append(f"--project-name={stack.project_name}")
    if stack.env_file is not None:
        argv.extend(("--env-file", str(stack.env_file.absolute())))
    return [*argv, *subcommand]


def _succeeded(result: ProcessResult) -> bool:
    return not result.timed_out and result.returncode == 0


def _require_success(result: ProcessResult, operation: str) -> None:
    if not _succeeded(result):
        reason = "timed out" if result.timed_out else f"failed (exit {result.returncode})"
        raise RuntimeError(f"{operation} {reason}.")


def _read_command(runner: _ArgvRunner, argv: Sequence[str], operation: str) -> bytes:
    try:
        result = runner(argv)
    except (TimeoutError, TimeoutExpired):
        raise RuntimeError(f"{operation} timed out.") from None
    except OSError as exc:
        raise RuntimeError(f"{operation} could not run (errno {exc.errno}).") from None
    _require_success(result, operation)
    if len(result.stdout) >= _READ_LIMIT:
        raise RuntimeError(f"{operation} output reached the capture limit.")
    return result.stdout


def filter_enabled_stacks(stacks: Sequence[StackSpec]) -> list[StackSpec]:
    """Select enabled declarations before constructing desired reconciliation items."""
    return [stack for stack in stacks if stack.enabled]


def _deployment_key(stack: StackSpec) -> tuple[str, str]:
    if stack.project_name is None:
        raise ValueError("Compose project name has not been resolved.")
    return stack.docker_context or "default", stack.project_name


def _stack_index(stacks: Sequence[StackSpec]) -> dict[str, StackSpec]:
    indexed = {stack.name: stack for stack in stacks}
    if len(indexed) != len(stacks):
        raise ValueError("Duplicate stack name.")
    keys = [_deployment_key(stack) for stack in stacks if stack.project_name is not None]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate Compose deployment in the same Docker context.")
    return indexed


def _validate_subcommand(subcommand: Sequence[str]) -> None:
    if isinstance(subcommand, (str, bytes)) or not subcommand or subcommand[0].startswith("-"):
        raise ValueError("A Compose subcommand argv is required.")
    # Compose inherits Docker's persistent flags; suffix options can override prefix options.
    for arg in subcommand[1:]:
        if arg == "--":
            break
        option = arg.split("=", 1)[0]
        if option in {"--project-name", "--context", "--host", "--config"} or (
            option.startswith("-") and not option.startswith("--") and set(option[1:]) & {"p", "c", "H"}
        ):
            raise ValueError("Compose subcommand cannot override deployment selectors.")


def _reject_json_constant(_: str) -> None:
    raise ValueError("Nonfinite values are not valid JSON.")


_LIFECYCLE_SUBCOMMANDS = frozenset({"up", "create", "start", "restart", "run"})


class HostLockError(RuntimeError):
    """Raised when another host recorded the deployment reservation for a shared data root."""


def _host_name() -> str:
    return socket.gethostname().split(".", 1)[0] or "localhost"


class ComposeRunner:
    """Execute Compose mutations under stable per-deployment guards and host reservations."""

    def __init__(
        self, lock_dir: Path, *, runner: _ArgvRunner = _read_argv, host: Callable[[], str] = _host_name,
        clock: Callable[[], float] = time.time, data_root: Path | None = None,
    ) -> None:
        self._lock_dir = Path(lock_dir)
        self._runner = runner
        self._host = host
        self._clock = clock
        self._data_root = data_root

    def _observe_command(self, argv: Sequence[str], operation: str) -> bytes:
        return _read_command(self._runner, argv, operation)

    def _bind(self, stacks: Sequence[StackSpec]) -> dict[str, StackSpec]:
        _stack_index(stacks)
        bound = []
        for stack in filter_enabled_stacks(stacks):
            if stack.project_name is None:
                raw = self._observe_command(_compose_argv(stack, ["config", "--format", "json"]), "Compose project lookup")
                try:
                    project = json.loads(raw)["name"]
                    if not isinstance(project, str) or not _PROJECT_NAME.fullmatch(project):
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    raise RuntimeError("Compose config did not identify a valid project name.") from None
                stack = stack.model_copy(update={"project_name": project})
            bound.append(stack)
        return _stack_index(bound)

    def _marker(self, context: str, project: str) -> Path:
        return self._lock_dir / (sha256_hex(json.dumps([context, project]).encode()) + ".lock")

    @contextmanager
    def _guard_for(self, context: str, project: str) -> Iterator[Path]:
        marker = self._marker(context, project)
        # The guard inode stays stable when the deployment marker is retired.
        with file_lock(self._lock_dir / ".guards" / marker.name):
            yield marker

    def _guard(self, stack: StackSpec) -> AbstractContextManager[Path]:
        return self._guard_for(*_deployment_key(stack))

    def _reserve_locked(self, stack: StackSpec, marker: Path) -> None:
        host = self._host()
        try:
            raw = marker.read_bytes()
        except FileNotFoundError:
            raw = b""
        if raw.strip():
            try:
                owner = json.loads(raw).get("host")
            except (ValueError, AttributeError):
                owner = None
            if isinstance(owner, str) and owner and owner != host:
                raise HostLockError(
                    f"Stack {stack.name} is reserved by host {owner}; if that host no longer runs it, "
                    f"release it with the unlock command."
                )
        context, project = _deployment_key(stack)
        record = {"stack": stack.name, "project": project, "context": context, "host": host,
                  "timestamp": int(self._clock()),
                  "data_root": None if self._data_root is None else str(self._data_root)}
        write_file_locked(marker, json.dumps(record, sort_keys=True).encode() + b"\n", file_mode=0o600,
                          already_locked=True)

    def acquire(self, stack: StackSpec) -> None:
        """Record this host's reservation for an enabled deployment, refusing another host's record."""
        with self._guard(stack) as marker:
            self._reserve_locked(stack, marker)

    def release(self, stack: StackSpec) -> bool:
        """Remove the deployment reservation regardless of owner (manual unlock)."""
        return self.release_deployment(*_deployment_key(stack))

    def release_deployment(self, context: str, project: str) -> bool:
        """Remove the reservation of a deployment identified by Docker context and Compose project."""
        with self._guard_for(context, project) as marker:
            try:
                marker.unlink()
            except FileNotFoundError:
                return False
            return True

    def reservations(self) -> list[dict[str, object]]:
        """Return recorded reservations; unreadable records are reported with an error field."""
        found = []
        for path in sorted(self._lock_dir.glob("*.lock")):
            try:
                record = json.loads(path.read_bytes() or b"{}")
                if not isinstance(record, dict):
                    raise ValueError
            except (OSError, ValueError):
                record = {"error": "unreadable reservation record"}
            found.append({"file": path.name, **record})
        return found

    def _run(self, stack: StackSpec, subcommand: Sequence[str], *, release_lock_after_down: bool) -> ProcessResult:
        context, project = _deployment_key(stack)
        with self._guard(stack) as marker:
            if subcommand[0] in _LIFECYCLE_SUBCOMMANDS:
                self._reserve_locked(stack, marker)
            result = self._runner(_compose_argv(stack, subcommand))
            if release_lock_after_down and _succeeded(result):
                remaining = self._observe_command(
                    _docker_argv(context, "ps", "--all", "--quiet", "--filter", f"label=com.docker.compose.project={project}"),
                    f"Post-down container check for {stack.name}",
                )
                if remaining.strip():
                    raise RuntimeError(f"Compose down left containers for {stack.name}.")
                marker.unlink(missing_ok=True)
        return result

    def run_selected(
        self,
        stacks: Sequence[StackSpec],
        subcommand: Sequence[str],
        *,
        release_lock_after_down: bool = False,
    ) -> dict[str, ProcessResult]:
        """Return command results for enabled, noncolliding deployments in input order."""
        _validate_subcommand(subcommand)
        if release_lock_after_down and subcommand[0] != "down":
            raise ValueError("Lock cleanup is only supported after Compose down.")
        return {
            name: self._run(stack, subcommand, release_lock_after_down=release_lock_after_down)
            for name, stack in self._bind(stacks).items()
        }

    def publish_bind_mount(
        self, spec: BindMountSpec, data: bytes, *, expected_digest: str | None = None
    ) -> WriteReceipt:
        """Validate encoded content before writing without replacing the mounted inode."""
        def validate(payload: bytes) -> None:
            try:
                if spec.format == "json":
                    json.loads(payload, parse_constant=_reject_json_constant)
                elif spec.format == "yaml":
                    yaml.safe_load(payload)
                else:
                    payload.decode("utf-8")
            except (ValueError, yaml.YAMLError):
                raise ValueError(f"Invalid {spec.format} bind-mount content.") from None

        # Keep the companion lock under the runner's lock directory rather than beside a directory-mounted file.
        guard = self._lock_dir / ".bind-mounts" / (sha256_hex(os.path.abspath(spec.target).encode("utf-8")) + ".lock")
        with file_lock(guard):
            return write_file_locked(
                spec.target, data, mode="bind_mount_inplace", file_mode=spec.file_mode,
                expected_digest=expected_digest, validate=validate, already_locked=True,
            )


_ContainerID = Annotated[str, Field(pattern=r"^[0-9a-f]{12,64}$")]


class _ContainerRow(BaseModel):
    id: _ContainerID = Field(alias="ID")
    service: str = Field(alias="Service", min_length=1)


class _LiveContainer(BaseModel):
    id: _ContainerID
    image: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    status: str
    running: bool = Field(strict=True)
    health: str | None = None


# Project only the evidence fields; full inspect exposes env and verbose health logs.
_INSPECT_FORMAT = ('{"id":{{json .Id}},"image":{{json .Image}},"status":{{json .State.Status}},'
                   '"running":{{json .State.Running}},'
                   '"health":{{with .State.Health}}{{json .Status}}{{else}}null{{end}}}')


_Rows = TypeAdapter(list[_ContainerRow])


class StackAdapter(ResourceAdapter):
    """Reconcile enabled stacks using live container observations."""

    name = "containers"

    def __init__(self, stacks: Sequence[StackSpec], compose_runner: ComposeRunner) -> None:
        self._stacks = _stack_index(stacks)
        self._compose = compose_runner

    def _observe(self, stack: StackSpec) -> ContainerObservation | None:
        operation = f"Compose ps for {stack.name}"
        raw = self._compose._observe_command(
            _compose_argv(stack, ["ps", "--format", "json", "--all"]), operation,
        ).strip()
        try:
            # Compose versions emit either an array or one JSON object per line.
            records = json.loads(raw) if raw.startswith(b"[") else [json.loads(line) for line in raw.splitlines()]
            rows = _Rows.validate_python(records)
        except ValueError:
            raise RuntimeError(f"{operation} returned invalid container data.") from None
        if not rows:
            return None

        raw_live = self._compose._observe_command(
            _docker_argv(stack.docker_context, "inspect", "--type", "container", "--format", _INSPECT_FORMAT,
                         *(row.id for row in rows)),
            f"Docker container inspection for {stack.name}",
        )
        images: dict[str, set[str]] = {}
        healthy = True
        try:
            live = [_LiveContainer.model_validate_json(line) for line in raw_live.splitlines()]
            seen = set()
            for row, container in zip(rows, live, strict=True):
                if not container.id.startswith(row.id) or container.id in seen:
                    raise ValueError
                seen.add(container.id)
                if not container.running or container.status != "running":
                    healthy = False
                    continue
                healthy &= container.health == "healthy"
                images.setdefault(row.service, set()).add(container.image)
        except ValueError:
            raise RuntimeError(f"Invalid live Docker container data for {stack.name}.") from None
        digests = {service: next(iter(ids)) for service, ids in images.items() if len(ids) == 1}
        return ContainerObservation(
            stack=stack.name, running_services=sorted(images), image_digests=digests,
            healthy=healthy and len(digests) == len(images),
        )

    def inspect(self) -> list[ResourceItem]:
        """Read existing enabled stacks without creating lock files."""
        return [
            ResourceItem(id=name, desired_state=current)
            for name, stack in self._compose._bind(list(self._stacks.values())).items()
            if (current := self._observe(stack)) is not None
        ]

    def apply_action(self, action: PlanAction) -> None:
        """Apply an add, update, or removal to an owned enabled stack."""
        if action.op == "noop":
            return
        stack = self._stacks.get(action.id)
        if stack is None:
            raise ValueError("Cannot reconcile an undeclared stack.")
        if not stack.enabled:
            return
        stack = self._compose._bind(list(self._stacks.values()))[action.id]
        remove = action.op == "remove"
        argv = ["down"] if remove else ["up", "-d"]
        if not remove and stack.services:
            argv.extend(("--", *stack.services))
        result = self._compose._run(stack, argv, release_lock_after_down=remove)
        _require_success(result, f"Compose {argv[0]} for {stack.name}")

    def verify(self, desired: Sequence[ResourceItem]) -> bool:
        """Require fresh healthy observations matching services and image IDs."""
        bound = None
        for item in desired:
            if not item.managed:
                continue
            stack = self._stacks.get(item.id)
            if stack is None:
                return False
            if not stack.enabled:
                continue
            if bound is None:
                bound = self._compose._bind(list(self._stacks.values()))
            current = self._observe(bound[item.id])
            if current is None or not current.healthy or current != item.desired_state:
                return False
        return True


class OrbStackAdapter:
    """Probe OrbStack and its Docker context and start it GUI-first with an explicit CLI fallback."""

    def __init__(
        self, *, runner: _ArgvRunner | None = None, docker_context: str = "orbstack",
        deadline_seconds: float = 25.0, probe_interval: float = 1.0, allow_cli_fallback: bool = False,
        gui_wait_seconds: float | None = None, owner_probe: Callable[[], str | None] | None = None,
        app_path: str = "OrbStack",
    ) -> None:
        if not (0 < deadline_seconds < math.inf and 0 <= probe_interval < math.inf):
            raise ValueError("Startup requires a positive finite deadline and finite nonnegative probe interval.")
        if gui_wait_seconds is not None and not (0 < gui_wait_seconds < math.inf):
            raise ValueError("GUI wait must be a positive finite number of seconds.")
        if not _SELECTOR.fullmatch(docker_context):
            raise ValueError("Invalid OrbStack Docker context.")
        if not app_path or "\0" in app_path:
            raise ValueError("Invalid OrbStack application path.")
        self._runner = runner
        self._docker_context = docker_context
        self._deadline_seconds = deadline_seconds
        self._probe_interval = probe_interval
        self._allow_cli_fallback = allow_cli_fallback
        self._gui_wait_seconds = gui_wait_seconds
        self._owner_probe = owner_probe
        self._app_path = app_path

    def _command(self, argv: Sequence[str], operation: str, deadline: float) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"{operation}: readiness deadline expired.")
        runner = self._runner if self._runner is not None else partial(_read_argv, timeout=remaining)
        raw = _read_command(runner, argv, operation)
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{operation}: readiness deadline expired.")
        return raw

    def _probe_orbctl(self, deadline: float) -> tuple[bytes | None, bool, str | None]:
        """Run `orbctl status`; return (raw_state_or_None, unavailable, detail_note)."""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, True, "orbctl status: readiness deadline expired."
        runner = self._runner if self._runner is not None else partial(_read_argv, timeout=remaining)
        try:
            result = runner(["orbctl", "status"])
        except (TimeoutError, TimeoutExpired):
            return None, True, "orbctl status timed out."
        except OSError as exc:
            return None, True, f"orbctl status could not run (errno {exc.errno})."
        if time.monotonic() >= deadline:
            return None, True, "orbctl status: readiness deadline expired."
        if result.timed_out:
            return None, True, "orbctl status timed out."
        observed = result.stdout.strip()
        if result.returncode != 0:
            # Cold or uninitialized orbctl can exit non-zero; treat as not-running (launchable), not missing.
            return observed or b"Stopped", False, f"orbctl status failed (exit {result.returncode})."
        return observed, False, None

    def _probe_status(self, deadline: float) -> OrbStackStatus:
        detail = []
        observed, unavailable, note = self._probe_orbctl(deadline)
        if note:
            detail.append(note)
        app_running = False
        status_unknown = unavailable
        if not unavailable and observed is not None:
            if observed == b"Running":
                app_running = True
            elif observed == b"Stopped":
                detail.append("OrbStack is stopped.")
            elif observed.lower().startswith(b"starting"):
                detail.append("OrbStack is starting.")
            else:
                # Transitional or non-Running state (e.g. Paused, empty): treat as not running so ensure_started can act.
                detail.append(f"OrbStack status is {observed.decode('utf-8', errors='replace') or 'empty'}.")
        ready = False
        try:
            ready = bool(self._command(
                _docker_argv(self._docker_context, "info", "--format", "{{.ServerVersion}}"), "docker info", deadline,
            ).strip())
            if not ready:
                detail.append("Docker did not report a server version.")
        except RuntimeError as exc:
            detail.append(str(exc))
        return OrbStackStatus(app_running=app_running, status_unknown=status_unknown,
                              docker_ready=ready, detail=" ".join(detail))

    def probe_status(self) -> OrbStackStatus:
        """Check both read-only interfaces within one deadline."""
        return self._probe_status(time.monotonic() + self._deadline_seconds)

    def _wait_ready(self, status: OrbStackStatus, until: float, deadline: float) -> OrbStackStatus:
        while not (status.app_running and status.docker_ready):
            remaining = min(until, deadline) - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(self._probe_interval, remaining))
            if time.monotonic() < deadline:
                status = self._probe_status(deadline)
        return status

    def ensure_started(self) -> OrbStackStatus:
        """Ensure OrbStack is running: wait if Starting, else launch GUI-first with optional CLI fallback."""
        started = time.monotonic()
        deadline = started + self._deadline_seconds
        status = self._probe_status(deadline)
        if status.status_unknown or (status.app_running and status.docker_ready):
            return status

        notes = []
        gui_until = deadline if self._gui_wait_seconds is None else started + self._gui_wait_seconds
        if not status.app_running:
            already_starting = "OrbStack is starting." in status.detail
            gui_failed = False
            if not already_starting:
                try:
                    self._command(["open", "-g", "-a", self._app_path], "open OrbStack", deadline)
                except RuntimeError as exc:
                    notes.append(str(exc))
                    gui_failed = True
            if not gui_failed:
                status = self._wait_ready(status, gui_until, deadline)
            if self._allow_cli_fallback and not status.app_running:
                status = self._probe_status(deadline)
                if not status.app_running and not status.status_unknown:
                    # The VM is attributed to the process that runs orbctl start; prefer the GUI path.
                    notes.append("Using orbctl start fallback.")
                    try:
                        self._command(["orbctl", "start"], "orbctl start", deadline)
                    except RuntimeError as fallback_error:
                        notes.append(str(fallback_error))

        status = self._wait_ready(status, deadline, deadline)
        if not (status.app_running and status.docker_ready):
            notes.append("OrbStack readiness deadline expired.")
        if self._owner_probe is not None and status.app_running:
            status.vm_owner = self._owner_probe()
        if notes:
            status.detail = " ".join(filter(None, [*notes, status.detail]))
        return status
